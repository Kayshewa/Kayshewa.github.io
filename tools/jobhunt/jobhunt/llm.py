"""Stage 2 — LLM fit assessment and comp estimation (spec §7.2, §7.3).

Only postings that clear the Stage 1 threshold reach this module, because every call
costs money and the rule scorer is free. Three rules shape everything here:

1. **The model may not invent.** The system prompt says so explicitly, and the schema
   gives it somewhere to put "the posting doesn't say" instead of a guess.
2. **A failed call degrades, it doesn't crash.** Parse failure retries once, then falls
   back to the rule score with an ``llm_failed`` flag. A bad API day costs precision,
   never the whole run.
3. **An estimate is never printed as fact.** The comp estimator returns null unless it
   can name its basis, and everything it produces renders with ``[est.]``.

The API key is read from ``ANTHROPIC_API_KEY`` and never written to disk or logs.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Config
from .logging import get_logger
from .models import CompRange, CompSource, Posting
from .scoring import ScoreBreakdown

log = get_logger("llm")

ModelT = TypeVar("ModelT", bound=BaseModel)

MODEL = "claude-sonnet-5"
API_KEY_ENV = "ANTHROPIC_API_KEY"

MAX_TOKENS = 4000
EFFORT = "low"

#: Published Claude Sonnet 5 rates, USD per million tokens. Introductory pricing is
#: lower; the higher standard rate is used so the estimate never under-promises.
INPUT_USD_PER_MTOK = 3.00
OUTPUT_USD_PER_MTOK = 15.00

#: Warn the operator above this per-run spend (spec §13).
COST_WARNING_USD = 3.00

#: How much posting text to send. Descriptions run long and the tail is usually
#: benefits boilerplate; this keeps per-call cost predictable.
MAX_DESCRIPTION_CHARS = 6000
MAX_RESUME_CHARS = 8000

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


class LLMUnavailable(RuntimeError):
    """No API key, or the SDK is not installed. The run continues without Stage 2."""


class LLMAssessment(BaseModel):
    """The strict JSON contract for the fit call (spec §7.2)."""

    model_config = ConfigDict(extra="forbid")

    fit_score: int = Field(ge=0, le=100)
    why_it_fits: list[str] = Field(min_length=1, max_length=4)
    watch_outs: list[str] = Field(min_length=1, max_length=3)
    dev_heaviness: Literal["low", "medium", "high"]
    comp_assessment: str | None = None


class CompEstimate(BaseModel):
    """The comp estimator's contract. ``low``/``high`` are null unless ``basis`` is set."""

    model_config = ConfigDict(extra="forbid")

    low: int | None = None
    high: int | None = None
    basis: str | None = None


ASSESSMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "fit_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "why_it_fits": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 2,
        },
        "watch_outs": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 1,
        },
        "dev_heaviness": {"type": "string", "enum": ["low", "medium", "high"]},
        "comp_assessment": {"type": ["string", "null"]},
    },
    "required": [
        "fit_score",
        "why_it_fits",
        "watch_outs",
        "dev_heaviness",
        "comp_assessment",
    ],
    "additionalProperties": False,
}

COMP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "low": {"type": ["integer", "null"]},
        "high": {"type": ["integer", "null"]},
        "basis": {"type": ["string", "null"]},
    },
    "required": ["low", "high", "basis"],
    "additionalProperties": False,
}

ASSESSMENT_SYSTEM = """\
You are screening job postings for one specific candidate. You produce JSON only.

Do not invent facts about the candidate or the posting. If the posting does not say
something, say that it does not say it — never fill the gap with what a posting like
this usually says. Every claim in `why_it_fits` must point at something actually
present in BOTH the resume/profile and the posting; if you cannot find two such
overlaps, say so in the line rather than manufacturing one.

`fit_score` judges this candidate against this posting, not the posting's general
quality. `watch_outs` is the single most real risk in taking this role — the thing
that would make the candidate regret it — not a generic caveat.

`dev_heaviness` estimates how much of the job is writing and shipping production
code: "low" is domain/customer work, "high" is a software engineering role wearing a
different title. The candidate is explicitly not seeking a heavy development role.

`comp_assessment` describes only what the posting states about compensation. If the
posting states nothing, return null — do not estimate here.\
"""

COMP_SYSTEM = """\
You estimate compensation ranges for job postings. You produce JSON only.

Return null for `low`, `high`, and `basis` unless you have a concrete, nameable basis
for the estimate — a comparable published range at the same company, a well-established
band for this title and level at this class of employer, or an explicit signal in the
posting. "It seems about right" is not a basis.

When you do estimate, `basis` must name the reasoning in one short phrase. An estimate
without a basis is worse than no estimate: the candidate will act on these numbers.

Estimate US total compensation (base plus expected bonus/OTE) in whole dollars.\
"""


@dataclass(slots=True)
class Usage:
    """Token and cost accounting across a run."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    failures: int = 0

    @property
    def estimated_usd(self) -> float:
        return (
            self.input_tokens / 1_000_000 * INPUT_USD_PER_MTOK
            + self.output_tokens / 1_000_000 * OUTPUT_USD_PER_MTOK
        )

    @property
    def over_budget(self) -> bool:
        return self.estimated_usd > COST_WARNING_USD

    def add(self, input_tokens: int, output_tokens: int) -> None:
        self.calls += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens


@dataclass(slots=True)
class LLMResult:
    """What Stage 2 produced for one posting."""

    assessment: LLMAssessment | None = None
    comp: CompRange | None = None
    flags: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.assessment is not None


def strip_fences(text: str) -> str:
    """Remove Markdown code fences the model may add despite the schema."""
    return _FENCE.sub("", text).strip()


def final_score(rule_score: int, llm_score: int) -> int:
    """0.4 × rule + 0.6 × LLM (spec §7.2)."""
    return max(0, min(100, round(0.4 * rule_score + 0.6 * llm_score)))


class LLMClient:
    """Thin wrapper over the Anthropic SDK with strict parsing and graceful failure."""

    def __init__(self, *, client: Any | None = None, model: str = MODEL) -> None:
        self.model = model
        self.usage = Usage()
        if client is not None:
            self._client = client
            return

        api_key = os.environ.get(API_KEY_ENV)
        if not api_key:
            raise LLMUnavailable(
                f"{API_KEY_ENV} is not set — Stage 2 skipped, rule scores only"
            )
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise LLMUnavailable(f"anthropic SDK unavailable: {exc}") from exc

        self._client = anthropic.Anthropic(api_key=api_key)

    # ---- transport --------------------------------------------------------

    def _call(self, system: str, prompt: str, schema: dict[str, Any]) -> str:
        """One request. Returns the raw text of the first text block.

        No sampling parameters: Claude Sonnet 5 rejects non-default ``temperature`` /
        ``top_p``. Depth is controlled with ``effort`` instead.
        """
        response = self._client.messages.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=system,
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": prompt}],
        )

        usage = getattr(response, "usage", None)
        if usage is not None:
            self.usage.add(
                int(getattr(usage, "input_tokens", 0) or 0),
                int(getattr(usage, "output_tokens", 0) or 0),
            )

        if getattr(response, "stop_reason", None) == "refusal":
            raise ValueError("model declined to assess this posting")

        for block in response.content:
            if getattr(block, "type", None) == "text":
                return str(block.text)
        raise ValueError("response contained no text block")

    def _call_json(
        self, system: str, prompt: str, schema: dict[str, Any], model: type[ModelT]
    ) -> ModelT:
        """Call, strip fences, validate. Raises on unusable output."""
        raw = self._call(system, prompt, schema)
        try:
            payload = json.loads(strip_fences(raw))
        except json.JSONDecodeError as exc:
            raise ValueError(f"response was not JSON: {exc}") from exc
        try:
            return model.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"response did not match the schema: {exc}") from exc

    # ---- stage 2 ----------------------------------------------------------

    def assess(
        self,
        posting: Posting,
        breakdown: ScoreBreakdown,
        config: Config,
    ) -> LLMResult:
        """Assess one posting. Retries once, then degrades to the rule score."""
        prompt = build_assessment_prompt(posting, breakdown, config)
        result = LLMResult()

        for attempt in (1, 2):
            try:
                result.assessment = self._call_json(
                    ASSESSMENT_SYSTEM, prompt, ASSESSMENT_SCHEMA, LLMAssessment
                )
                return result
            except ValueError as exc:
                log.warning(
                    "llm assessment unusable",
                    extra={"title": posting.title, "attempt": attempt, "error": str(exc)},
                )
            except Exception as exc:  # noqa: BLE001 - transport errors vary by SDK version
                log.error(
                    "llm call failed",
                    extra={"title": posting.title, "attempt": attempt, "error": str(exc)},
                )
                break

        self.usage.failures += 1
        result.flags.append("llm_failed")
        return result

    def estimate_comp(self, posting: Posting) -> CompRange | None:
        """Estimate comp only when the model can name a basis (spec §7.3)."""
        prompt = build_comp_prompt(posting)
        try:
            estimate = self._call_json(COMP_SYSTEM, prompt, COMP_SCHEMA, CompEstimate)
        except Exception as exc:  # noqa: BLE001 - never fail a run over an estimate
            log.warning(
                "comp estimate unavailable", extra={"title": posting.title, "error": str(exc)}
            )
            return None

        if not estimate.basis or (estimate.low is None and estimate.high is None):
            log.debug("comp estimate declined for lack of basis", extra={"title": posting.title})
            return None

        return CompRange(
            low=estimate.low,
            high=estimate.high,
            currency="USD",
            source=CompSource.ESTIMATED,
        )



def _truncate(text: str | None, limit: int) -> str:
    if not text:
        return "(not provided)"
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…[truncated]"


def build_assessment_prompt(
    posting: Posting, breakdown: ScoreBreakdown, config: Config
) -> str:
    """Assemble the fit-assessment prompt from the profile, resume, and posting."""
    profile = config.profile
    domains = ", ".join(profile.domains)
    strengths = "\n".join(f"- {s}" for s in profile.strengths)
    anti = "\n".join(f"- {a}" for a in profile.anti_targets)
    posted = posting.posted_at.date().isoformat() if posting.posted_at else "not stated"

    return f"""\
<candidate_profile>
Current role: {profile.identity.current_role}
Experience: {profile.identity.years_experience} years
Location: {profile.identity.location}
Degree: {profile.identity.degree}

Domain expertise: {domains}

Strengths:
{strengths}

Explicitly NOT looking for:
{anti}
</candidate_profile>

<resume>
{_truncate(config.resume, MAX_RESUME_CHARS)}
</resume>

<posting>
Company: {posting.company}
Title: {posting.title}
Location: {posting.location or "not stated"}
Posted: {posted}
Compensation stated in posting: {_describe_comp(posting.comp)}

Description:
{_truncate(posting.description_text, MAX_DESCRIPTION_CHARS)}
</posting>

<rule_score_for_context>
{breakdown.explain()}
</rule_score_for_context>

Assess this posting for this candidate. Return JSON matching the required schema:
two `why_it_fits` lines each citing a specific overlap between the resume and this
posting, one `watch_outs` line naming the real risk, a `dev_heaviness` rating, and
`comp_assessment` describing only what the posting itself states about pay (null if
it states nothing)."""


def build_comp_prompt(posting: Posting) -> str:
    return f"""\
<posting>
Company: {posting.company}
Title: {posting.title}
Location: {posting.location or "not stated"}

Description:
{_truncate(posting.description_text, MAX_DESCRIPTION_CHARS)}
</posting>

Estimate US total compensation for this role. If you cannot name a concrete basis for
the estimate, return null for every field."""


def _describe_comp(comp: CompRange) -> str:
    if comp.source is CompSource.PUBLISHED and (comp.low or comp.high):
        return f"{comp.low or '?'}–{comp.high or '?'} {comp.currency} (published)"
    return "not published"
