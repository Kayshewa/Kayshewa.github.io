"""The collection pipeline: fetch → normalize → store.

Phase 1 stops here on purpose. Nothing in this module filters or scores; it exists so
real postings land in the database and can be inspected before any judgement is layered
on top.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import Config
from .db import Database, utcnow
from .http import HttpClient
from .logging import get_logger
from .models import Company, Posting, RunStats, SourceHealth
from .normalize import to_posting
from .sources import adapter_for
from .sources.base import SourceDegraded, SourceError

log = get_logger("pipeline")


@dataclass(slots=True)
class CollectionResult:
    postings: list[Posting] = field(default_factory=list)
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

        postings = [to_posting(raw, company, now=stamp) for raw in raw_postings]
        postings = _dedupe_within_run(postings)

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
