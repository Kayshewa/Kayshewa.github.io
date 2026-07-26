"""The collection pipeline: fetch → normalize → filter → score → store.

Stage 2 (the LLM fit assessment) is not built yet, so ``final_score`` stays unset and
the rule score is the only judgement recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import Config
from .db import Database, utcnow
from .filters import FilterReport, apply_filters
from .http import HttpClient
from .llm import LLMAssessment, LLMClient, final_score
from .logging import get_logger
from .models import Company, CompSource, Posting, PostingStatus, RunStats, SourceHealth
from .normalize import to_posting
from .scoring import ScoreBreakdown, llm_stage_threshold, rule_score
from .sources import adapter_for
from .sources.base import SourceDegraded, SourceError

log = get_logger("pipeline")


@dataclass(slots=True)
class ScoredPosting:
    """A posting that cleared the hard filters, with its score and the reasoning."""

    posting: Posting
    report: FilterReport
    breakdown: ScoreBreakdown
    company: Company
    assessment: LLMAssessment | None = None

    @property
    def rule_score(self) -> int:
        return self.breakdown.total

    @property
    def score(self) -> int:
        """The score to rank and surface on: blended when Stage 2 ran, rule otherwise."""
        if self.assessment is None:
            return self.breakdown.total
        return final_score(self.breakdown.total, self.assessment.fit_score)

    @property
    def why_it_fits(self) -> list[str]:
        return self.assessment.why_it_fits if self.assessment else []

    @property
    def watch_outs(self) -> list[str]:
        if self.assessment:
            return self.assessment.watch_outs
        penalties = [p.detail for p in self.breakdown.penalties]
        return penalties or ["not assessed — rule score only"]


@dataclass(slots=True)
class RejectedPosting:
    posting: Posting
    reason: str


@dataclass(slots=True)
class CollectionResult:
    postings: list[Posting] = field(default_factory=list)
    scored: list[ScoredPosting] = field(default_factory=list)
    rejected: list[RejectedPosting] = field(default_factory=list)
    new_ids: set[str] = field(default_factory=set)
    health: list[SourceHealth] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def sources_ok(self) -> int:
        return sum(1 for h in self.health if h.ok)

    @property
    def sources_failed(self) -> int:
        return sum(1 for h in self.health if not h.ok)

    @property
    def errors(self) -> list[str]:
        return [f"{h.company}: {h.error}" for h in self.health if h.error]

    def ranked(self, min_score: int = 0) -> list[ScoredPosting]:
        """Scored postings at or above ``min_score``, best first."""
        qualifying = [item for item in self.scored if item.score >= min_score]
        return sorted(qualifying, key=lambda item: item.score, reverse=True)


def collect(
    config: Config,
    http: HttpClient,
    *,
    db: Database | None = None,
    companies: list[Company] | None = None,
    now: datetime | None = None,
) -> CollectionResult:
    """Fetch every configured company. A failing source degrades; it never aborts."""
    stamp = now or utcnow()
    targets = companies if companies is not None else config.companies
    result = CollectionResult()

    for company in targets:
        if not company.enabled:
            result.skipped.append(f"{company.name} (disabled)")
            continue

        adapter_cls = adapter_for(company.ats)
        if adapter_cls is None or not company.token:
            reason = "no ATS resolved" if not company.token else f"no adapter for {company.ats}"
            result.skipped.append(f"{company.name} ({reason})")
            continue

        adapter = adapter_cls(http)
        try:
            raw_postings = adapter.fetch(company)
        except SourceDegraded as exc:
            log.warning("source degraded", extra={"company": company.name, "error": str(exc)})
            result.health.append(
                SourceHealth(
                    source=adapter.name,
                    company=company.name,
                    ok=False,
                    degraded=True,
                    error=str(exc),
                )
            )
            continue
        except SourceError as exc:
            log.error("source failed", extra={"company": company.name, "error": str(exc)})
            result.health.append(
                SourceHealth(source=adapter.name, company=company.name, ok=False, error=str(exc))
            )
            continue

        postings = _dedupe_within_run([to_posting(raw, company, now=stamp) for raw in raw_postings])

        for posting in postings:
            _evaluate(posting, company, config, result, stamp)

        if db is not None:
            for posting in postings:
                if db.upsert_posting(posting):
                    result.new_ids.add(posting.id)

        result.postings.extend(postings)
        result.health.append(
            SourceHealth(
                source=adapter.name, company=company.name, ok=True, postings=len(postings)
            )
        )

    return result


def _evaluate(
    posting: Posting,
    company: Company,
    config: Config,
    result: CollectionResult,
    stamp: datetime,
) -> None:
    """Filter and score one posting in place, recording the outcome on the result."""
    report = apply_filters(posting, config, now=stamp)

    # Comp resolved during filtering (structured field, else a pay-transparency block).
    posting.comp = report.comp
    for flag in report.flags:
        if flag not in posting.flags:
            posting.flags.append(flag)

    if not report.passed:
        reason = report.rejection_reason or "filtered out"
        posting.flags.append(f"filtered:{reason}")
        result.rejected.append(RejectedPosting(posting=posting, reason=reason))
        log.debug(
            "posting filtered out",
            extra={"company": company.name, "title": posting.title, "reason": reason},
        )
        return

    breakdown = rule_score(posting, report, config, company_relevance=company.domain_relevance)
    posting.rule_score = breakdown.total
    result.scored.append(
        ScoredPosting(posting=posting, report=report, breakdown=breakdown, company=company)
    )


def assess(
    result: CollectionResult,
    llm: LLMClient,
    config: Config,
    *,
    threshold: int | None = None,
    max_calls: int | None = None,
    estimate_comp: bool = True,
) -> None:
    """Run Stage 2 over the postings that cleared the rule threshold (spec §7.2).

    Mutates ``result`` in place. Cheap deterministic scoring has already gated this,
    so only the survivors cost money; ``max_calls`` bounds the bill further.

    The gate is per-posting rather than flat: a title the rules couldn't classify
    forfeits all 30 role points, so judging it by the same number as a clear match
    would exclude precisely the postings that need reading. ``threshold`` overrides
    both gates, for callers that want one fixed number.
    """
    candidates = [
        item
        for item in result.scored
        if item.breakdown.total
        >= (threshold if threshold is not None else llm_stage_threshold(item.breakdown.flags))
    ]
    # Clear matches first, so a --max-llm-calls cap spends on certainties before it
    # spends on postings we're only curious about.
    candidates.sort(key=lambda item: item.breakdown.total, reverse=True)

    if max_calls is not None:
        skipped = candidates[max_calls:]
        for item in skipped:
            item.posting.flags.append("llm_skipped_call_cap")
        candidates = candidates[:max_calls]
        if skipped:
            log.warning(
                "LLM call cap reached — remaining postings keep their rule score",
                extra={"capped_at": max_calls, "skipped": len(skipped)},
            )

    for item in candidates:
        assessment = llm.assess(item.posting, item.breakdown, config)
        for flag in assessment.flags:
            if flag not in item.posting.flags:
                item.posting.flags.append(flag)

        if assessment.assessment is not None:
            item.assessment = assessment.assessment
            item.posting.final_score = item.score

        # Comp estimation is a second call, so only spend it where comp is the
        # missing piece — a published range is authoritative and needs no estimate.
        if estimate_comp and item.report.comp.source is CompSource.UNKNOWN:
            estimated = llm.estimate_comp(item.posting)
            if estimated is not None:
                item.posting.comp = estimated
                item.report.comp = estimated
                item.posting.flags.append("comp_estimated")

    log.info(
        "llm stage complete",
        extra={
            "assessed": len(candidates),
            "calls": llm.usage.calls,
            "failures": llm.usage.failures,
            "estimated_usd": round(llm.usage.estimated_usd, 2),
        },
    )


@dataclass(slots=True)
class Closure:
    """A previously-known posting that has stopped resolving."""

    id: str
    title: str
    company: str
    url: str


#: How many past successful fetches to consider when judging whether a source has
#: gone quiet. Short enough to react within a week, long enough that one odd day
#: doesn't set the baseline.
COVERAGE_LOOKBACK_RUNS = 5


def detect_coverage_regressions(
    db: Database,
    health: list[SourceHealth],
    *,
    lookback: int = COVERAGE_LOOKBACK_RUNS,
) -> list[str]:
    """Flag sources that fetched cleanly but returned nothing after previously returning jobs.

    ``SourceHealth(ok=True, postings=0)`` is the most dangerous state this tool can be
    in, because it is indistinguishable from health. A board that renamed a JSON key,
    moved to a new API version, or started returning an empty envelope to our
    User-Agent produces exactly that — a clean 200, zero jobs, no error, and a digest
    that quietly stops mentioning an employer. The fixtures are hand-authored, so this
    is a live risk for every adapter here, not a hypothetical.

    History is the only signal available: a source that returned jobs on any of its
    recent successful fetches and now returns none has either genuinely emptied out or
    broken, and the two are worth telling apart by hand.

    Marks the affected entries ``degraded`` in place and returns one warning per
    regression. Deliberately *not* an error: a small employer really can close every
    req, and a run that exits non-zero on a legitimate empty board every morning would
    teach the reader to ignore the exit code — which is the signal that matters when a
    source truly dies.
    """
    warnings: list[str] = []
    for entry in health:
        if not entry.ok or entry.postings > 0:
            continue
        history = db.recent_posting_counts(entry.company, entry.source, runs=lookback)
        if not history or max(history) == 0:
            continue

        best = max(history)
        entry.degraded = True
        entry.error = (
            f"returned 0 postings but was returning up to {best} in the last "
            f"{len(history)} fetches — the board may have emptied, or the adapter "
            "may have stopped parsing it"
        )
        warnings.append(f"{entry.company}: {entry.error}")
        log.warning(
            "source returned nothing after previously returning jobs",
            extra={"company": entry.company, "source": entry.source, "previous_max": best},
        )
    return warnings


#: How many surfacing candidates to liveness-check per run. The digest surfaces a
#: handful of roles, so this is generous; the cap only exists so a pathological run
#: can't turn into hundreds of requests.
LINK_CHECK_LIMIT = 30


def verify_links(
    items: list[ScoredPosting],
    http: HttpClient,
    *,
    limit: int = LINK_CHECK_LIMIT,
) -> int:
    """Confirm each candidate's link is live, and flag the ones that aren't.

    Spec §1 asks that every posting in the digest have a link "verified live in that
    run". Closure detection doesn't cover this: it only looks at postings the run
    *didn't* see, on the reasoning that anything the board still lists is open. That
    holds for the req, not for the URL — boards list jobs whose public link 404s,
    redirects to a careers home page, or points at a region we can't reach.

    A dead link never removes the role. It's still a real posting from a real board,
    and the company is still hiring; the reader just can't trust that one URL. So it
    surfaces carrying ``link_unverified``, which the digest renders as ``[unverified]``
    next to the link. Dropping it silently would be the worse failure.

    Returns the number of candidates whose link did not resolve.
    """
    unverified = 0
    for item in items[:limit]:
        if http.url_resolves(str(item.posting.url)):
            continue
        unverified += 1
        if "link_unverified" not in item.posting.flags:
            item.posting.flags.append("link_unverified")
        log.warning(
            "posting link did not resolve",
            extra={"company": item.posting.company, "title": item.posting.title},
        )

    if len(items) > limit:
        log.warning(
            "link check capped",
            extra={"candidates": len(items), "checked": limit},
        )
    return unverified


def detect_closures(
    db: Database,
    http: HttpClient,
    seen_ids: set[str],
    *,
    limit: int = 40,
) -> list[Closure]:
    """Find postings that vanished since we last saw them (spec §8).

    Only checks rows this run *didn't* see — anything the board still lists is alive
    by definition. Each check is a live request, so the count is capped; unchecked
    rows keep their current status rather than being guessed at.
    """
    candidates = [
        row
        for row in db.list_postings()
        if row["id"] not in seen_ids
        and row["status"] in {PostingStatus.ACTIVE.value, PostingStatus.SURFACED.value}
    ]

    closures: list[Closure] = []
    for row in candidates[:limit]:
        if http.url_resolves(row["url"]):
            continue
        db.set_status(row["id"], PostingStatus.CLOSED)
        closures.append(
            Closure(id=row["id"], title=row["title"], company=row["company"], url=row["url"])
        )
        log.info("posting closed", extra={"company": row["company"], "title": row["title"]})

    if len(candidates) > limit:
        log.warning(
            "closure check capped",
            extra={"candidates": len(candidates), "checked": limit},
        )

    return closures


def _dedupe_within_run(postings: list[Posting]) -> list[Posting]:
    """Collapse identical ids inside one company's fetch, keeping the first seen."""
    seen: set[str] = set()
    unique: list[Posting] = []
    for posting in postings:
        if posting.id in seen:
            log.debug(
                "duplicate posting collapsed",
                extra={"company": posting.company, "title": posting.title},
            )
            continue
        seen.add(posting.id)
        unique.append(posting)
    return unique


def run_stats(result: CollectionResult, started_at: datetime) -> RunStats:
    return RunStats(
        started_at=started_at,
        finished_at=utcnow(),
        sources_ok=result.sources_ok,
        sources_failed=result.sources_failed,
        postings_seen=len(result.postings),
        postings_new=len(result.new_ids),
        errors=result.errors,
    )
