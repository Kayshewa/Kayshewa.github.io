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
from .logging import get_logger
from .models import Company, Posting, RunStats, SourceHealth
from .normalize import to_posting
from .scoring import ScoreBreakdown, rule_score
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

    @property
    def score(self) -> int:
        return self.breakdown.total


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
