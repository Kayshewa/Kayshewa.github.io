"""Stage 2 tests. The Anthropic API is mocked — no network, no key, no spend."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from jobhunt.config import Config
from jobhunt.filters import FilterReport, apply_filters
from jobhunt.llm import (
    ASSESSMENT_SYSTEM,
    COMP_SYSTEM,
    LLMAssessment,
    LLMClient,
    LLMUnavailable,
    Usage,
    build_assessment_prompt,
    final_score,
    strip_fences,
)
from jobhunt.models import ATS, Company, CompRange, CompSource, Posting
from jobhunt.pipeline import CollectionResult, ScoredPosting
from jobhunt.pipeline import assess as pipeline_assess
from jobhunt.scoring import Component, ScoreBreakdown, rule_score

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)

GOOD_JSON = {
    "fit_score": 88,
    "why_it_fits": [
        "Eight years across oil & gas and industrial AI maps onto this role's upstream customer base.",
        "The PEMS emissions-monitoring work at ExxonMobil is the same measurement problem this team sells into.",
    ],
    "watch_outs": ["The posting does not say how the role splits between pre- and post-sales."],
    "dev_heaviness": "low",
    "comp_assessment": "Posting states $210,000-$260,000 base.",
}


def posting(**overrides: object) -> Posting:
    defaults: dict[str, object] = {
        "id": "a" * 64,
        "company": "Example Corp",
        "title": "Principal Value Engineer, Energy",
        "normalized_title": "principal value engineer energy",
        "location": "Houston, TX",
        "url": "https://boards.greenhouse.io/examplecorp/jobs/1",
        "source": "greenhouse",
        "external_id": "1",
        "posted_at": NOW - timedelta(days=5),
        "first_seen": NOW,
        "last_seen": NOW,
        "description_text": "Partner with upstream oil & gas operators on predictive maintenance.",
    }
    defaults.update(overrides)
    return Posting.model_validate(defaults)


# ---- fake SDK ------------------------------------------------------------


@dataclass
class FakeBlock:
    text: str
    type: str = "text"


@dataclass
class FakeUsage:
    input_tokens: int = 1200
    output_tokens: int = 220


@dataclass
class FakeResponse:
    content: list[FakeBlock]
    usage: FakeUsage
    stop_reason: str = "end_turn"


class FakeMessages:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("more calls than queued responses")
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeAnthropic:
    def __init__(self, *responses: Any) -> None:
        self.messages = FakeMessages(list(responses))


def text_response(payload: object) -> FakeResponse:
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return FakeResponse(content=[FakeBlock(text=body)], usage=FakeUsage())


def client_for(*responses: Any) -> LLMClient:
    return LLMClient(client=FakeAnthropic(*responses))


def fake_calls(client: LLMClient) -> list[dict[str, Any]]:
    """The requests the fake SDK received."""
    fake: FakeAnthropic = client._client
    return fake.messages.calls


def breakdown_for(post: Posting, config: Config) -> tuple[FilterReport, ScoreBreakdown]:
    report = apply_filters(post, config, now=NOW)
    return report, rule_score(post, report, config, company_relevance=1.0)


# ---- construction --------------------------------------------------------


def test_missing_api_key_degrades_rather_than_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key means no Stage 2 — the run still produces rule scores."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable, match="ANTHROPIC_API_KEY"):
        LLMClient()


# ---- the happy path ------------------------------------------------------


def test_assessment_parses(config: Config) -> None:
    post = posting()
    report, breakdown = breakdown_for(post, config)
    client = client_for(text_response(GOOD_JSON))

    result = client.assess(post, breakdown, config)

    assert result.ok
    assert result.assessment is not None
    assert result.assessment.fit_score == 88
    assert len(result.assessment.why_it_fits) == 2
    assert result.assessment.dev_heaviness == "low"
    assert result.flags == []


def test_request_uses_the_spec_model_and_no_sampling_params(config: Config) -> None:
    """Claude Sonnet 5 rejects non-default temperature/top_p — they must be absent."""
    post = posting()
    report, breakdown = breakdown_for(post, config)
    client = client_for(text_response(GOOD_JSON))
    client.assess(post, breakdown, config)

    call = fake_calls(client)[0]
    assert call["model"] == "claude-sonnet-5"
    assert "temperature" not in call
    assert "top_p" not in call
    assert "top_k" not in call
    assert call["output_config"]["format"]["type"] == "json_schema"


def test_system_prompt_forbids_invention(config: Config) -> None:
    assert "Do not invent facts" in ASSESSMENT_SYSTEM
    assert "does not say" in ASSESSMENT_SYSTEM


# ---- defensive parsing ---------------------------------------------------


@pytest.mark.parametrize(
    "wrapped",
    [
        "```json\n{body}\n```",
        "```\n{body}\n```",
        "  {body}  ",
    ],
)
def test_code_fences_are_stripped(wrapped: str, config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    body = wrapped.format(body=json.dumps(GOOD_JSON))
    client = client_for(text_response(body))

    result = client.assess(post, breakdown, config)
    assert result.ok


def test_strip_fences_leaves_clean_json_alone() -> None:
    assert strip_fences('{"a": 1}') == '{"a": 1}'


def test_malformed_json_retries_once_then_degrades(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    client = client_for(text_response("not json at all"), text_response("still not json"))

    result = client.assess(post, breakdown, config)

    assert not result.ok
    assert "llm_failed" in result.flags
    assert len(fake_calls(client)) == 2
    assert client.usage.failures == 1


def test_retry_succeeds_on_the_second_attempt(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    client = client_for(text_response("garbage"), text_response(GOOD_JSON))

    result = client.assess(post, breakdown, config)

    assert result.ok
    assert result.flags == []


def test_schema_violation_is_rejected(config: Config) -> None:
    """A score outside 0-100 is not a usable answer."""
    post = posting()
    _, breakdown = breakdown_for(post, config)
    bad = {**GOOD_JSON, "fit_score": 150}
    client = client_for(text_response(bad), text_response(bad))

    result = client.assess(post, breakdown, config)
    assert not result.ok
    assert "llm_failed" in result.flags


def test_transport_error_degrades_without_retry(config: Config) -> None:
    """A network failure won't fix itself on an immediate retry."""
    post = posting()
    _, breakdown = breakdown_for(post, config)
    client = client_for(RuntimeError("connection reset"))

    result = client.assess(post, breakdown, config)

    assert not result.ok
    assert "llm_failed" in result.flags
    assert len(fake_calls(client)) == 1


def test_refusal_is_treated_as_unusable(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    refusal = FakeResponse(content=[], usage=FakeUsage(), stop_reason="refusal")
    client = client_for(refusal, refusal)

    result = client.assess(post, breakdown, config)
    assert not result.ok


# ---- the prompt ----------------------------------------------------------


def test_prompt_carries_profile_posting_and_resume(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    prompt = build_assessment_prompt(post, breakdown, config)

    assert "C3.ai" in prompt                      # profile
    assert "Principal Value Engineer" in prompt   # posting title
    assert "Houston, TX" in prompt                # posting location
    assert "oil & gas" in prompt                  # domains
    assert "production software engineering ownership" in prompt   # anti-targets


def test_prompt_says_when_comp_is_unpublished(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    assert "not published" in build_assessment_prompt(post, breakdown, config)


def test_prompt_reports_a_published_range(config: Config) -> None:
    post = posting(comp=CompRange(low=210000, high=260000, source=CompSource.PUBLISHED))
    _, breakdown = breakdown_for(post, config)
    prompt = build_assessment_prompt(post, breakdown, config)
    assert "210000" in prompt and "published" in prompt


def test_long_description_is_truncated(config: Config) -> None:
    post = posting(description_text="x" * 20000)
    _, breakdown = breakdown_for(post, config)
    prompt = build_assessment_prompt(post, breakdown, config)
    assert "[truncated]" in prompt
    assert len(prompt) < 20000


# ---- comp estimation -----------------------------------------------------


def test_comp_estimate_requires_a_basis() -> None:
    """No basis means no number — the candidate would act on it."""
    client = client_for(text_response({"low": 200000, "high": 250000, "basis": None}))
    assert client.estimate_comp(posting()) is None


def test_comp_estimate_with_basis_is_marked_estimated() -> None:
    client = client_for(
        text_response(
            {"low": 200000, "high": 250000, "basis": "published band for principal ICs at this employer"}
        )
    )
    comp = client.estimate_comp(posting())
    assert comp is not None
    assert comp.low == 200000
    assert comp.source is CompSource.ESTIMATED


def test_comp_estimate_all_null_returns_none() -> None:
    client = client_for(text_response({"low": None, "high": None, "basis": None}))
    assert client.estimate_comp(posting()) is None


def test_comp_estimate_failure_never_breaks_the_run() -> None:
    client = client_for(RuntimeError("boom"))
    assert client.estimate_comp(posting()) is None


def test_comp_system_prompt_demands_a_basis() -> None:
    assert "Return null" in COMP_SYSTEM
    assert "basis" in COMP_SYSTEM


# ---- score blending ------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "llm", "expected"),
    [
        (100, 100, 100),
        (0, 0, 0),
        (80, 90, 86),     # 0.4*80 + 0.6*90
        (90, 60, 72),     # the LLM's judgement dominates
        (60, 95, 81),
    ],
)
def test_final_score_weighting(rule: int, llm: int, expected: int) -> None:
    assert final_score(rule, llm) == expected


def test_final_score_is_clamped() -> None:
    assert 0 <= final_score(0, 0) <= 100
    assert 0 <= final_score(100, 100) <= 100


# ---- cost accounting -----------------------------------------------------


def test_usage_accumulates_and_prices() -> None:
    usage = Usage()
    usage.add(1_000_000, 100_000)
    assert usage.calls == 1
    # 1M input at $3 + 100k output at $15/M = $3.00 + $1.50
    assert usage.estimated_usd == pytest.approx(4.50)


def test_over_budget_flag() -> None:
    usage = Usage()
    assert not usage.over_budget
    usage.add(2_000_000, 0)  # $6
    assert usage.over_budget


def test_usage_tracked_across_calls(config: Config) -> None:
    post = posting()
    _, breakdown = breakdown_for(post, config)
    client = client_for(text_response(GOOD_JSON), text_response(GOOD_JSON))
    client.assess(post, breakdown, config)
    client.assess(post, breakdown, config)
    assert client.usage.calls == 2
    assert client.usage.input_tokens == 2400
    assert client.usage.estimated_usd > 0


def test_assessment_model_rejects_extra_fields() -> None:
    with pytest.raises(Exception):
        LLMAssessment.model_validate({**GOOD_JSON, "sneaky": "value"})


# ---- the Stage 2 gate, end to end ----------------------------------------


def scored_at(points: int, config: Config, *, flags: list[str] | None = None) -> ScoredPosting:
    """A ScoredPosting pinned to an exact rule score, for gate tests."""
    post = posting()
    report = apply_filters(post, config, now=NOW)
    breakdown = ScoreBreakdown(
        components=[Component("domain", points, 100, "fixed for test")],
        flags=list(flags or []),
    )
    return ScoredPosting(
        posting=post,
        report=report,
        breakdown=breakdown,
        company=Company(name="Example Corp", ats=ATS.GREENHOUSE, token="examplecorp"),
    )


def test_a_low_scoring_clear_match_is_not_assessed(config: Config) -> None:
    result = CollectionResult(scored=[scored_at(45, config)])
    client = client_for()  # no queued responses: any call would fail the test

    pipeline_assess(result, client, config, estimate_comp=False)

    assert fake_calls(client) == []
    assert result.scored[0].assessment is None


def test_an_ambiguous_title_at_the_same_score_is_assessed(config: Config) -> None:
    """The point of the split gate: this is the posting only the model can judge."""
    result = CollectionResult(scored=[scored_at(45, config, flags=["needs_classification"])])
    client = client_for(text_response(GOOD_JSON))

    pipeline_assess(result, client, config, estimate_comp=False)

    assert len(fake_calls(client)) == 1
    assert result.scored[0].assessment is not None


def test_an_ambiguous_title_below_the_lower_gate_is_still_skipped(config: Config) -> None:
    result = CollectionResult(scored=[scored_at(30, config, flags=["needs_classification"])])
    client = client_for()

    pipeline_assess(result, client, config, estimate_comp=False)

    assert fake_calls(client) == []


def test_clear_matches_are_assessed_before_ambiguous_ones(config: Config) -> None:
    """Under a call cap, spend on certainties first."""
    ambiguous = scored_at(45, config, flags=["needs_classification"])
    clear = scored_at(80, config)
    result = CollectionResult(scored=[ambiguous, clear])
    client = client_for(text_response(GOOD_JSON))

    pipeline_assess(result, client, config, max_calls=1, estimate_comp=False)

    assert len(fake_calls(client)) == 1
    assert clear.assessment is not None
    assert ambiguous.assessment is None
    assert "llm_skipped_call_cap" in ambiguous.posting.flags


def test_an_explicit_threshold_overrides_both_gates(config: Config) -> None:
    result = CollectionResult(
        scored=[scored_at(45, config, flags=["needs_classification"]), scored_at(45, config)]
    )
    client = client_for()

    pipeline_assess(result, client, config, threshold=50, estimate_comp=False)

    assert fake_calls(client) == []
