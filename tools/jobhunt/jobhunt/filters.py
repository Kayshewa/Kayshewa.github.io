"""Hard filters (spec §3).

Each filter is a pure function of (posting, config) → Verdict. No I/O, no shared state,
no ordering dependency — so each is individually testable and a failure is traceable to
one rule with one reason string.

The bias throughout: **when a signal is missing, keep the posting and flag it.** A role
dropped for a blank location field is an opportunity lost silently, which is the failure
mode the spec cares most about. Only an explicit disqualifying signal rejects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .classify import (
    ClassificationPath,
    RoleVerdict,
    SeniorityLevel,
    classify_role,
    classify_seniority,
)
from .comp import best_comp, clearly_below
from .config import Config
from .db import utcnow
from .location import LocationKind, LocationVerdict, classify_location
from .models import CompRange, Posting


@dataclass(frozen=True, slots=True)
class Verdict:
    """One filter's decision, with the reason it reached it."""

    name: str
    passed: bool
    reason: str
    flags: tuple[str, ...] = ()


@dataclass(slots=True)
class FilterReport:
    """Every filter's verdict for one posting, plus the derived facts scoring needs."""

    verdicts: list[Verdict] = field(default_factory=list)
    location: LocationVerdict | None = None
    role: RoleVerdict | None = None
    comp: CompRange = CompRange()
    seniority_level: SeniorityLevel = SeniorityLevel.UNSTATED

    @property
    def passed(self) -> bool:
        return all(verdict.passed for verdict in self.verdicts)

    @property
    def flags(self) -> list[str]:
        seen: list[str] = []
        for verdict in self.verdicts:
            for flag in verdict.flags:
                if flag not in seen:
                    seen.append(flag)
        return seen

    @property
    def rejections(self) -> list[Verdict]:
        return [verdict for verdict in self.verdicts if not verdict.passed]

    @property
    def rejection_reason(self) -> str | None:
        rejected = self.rejections
        return f"{rejected[0].name}: {rejected[0].reason}" if rejected else None


# ---- filter 1: location ---------------------------------------------------


def filter_location(posting: Posting, config: Config) -> tuple[Verdict, LocationVerdict]:
    verdict = classify_location(posting.location, config.filters.location)

    if verdict.kind is LocationKind.UNKNOWN:
        # No location stated is common on lean ATS boards. Keep and flag.
        return (
            Verdict("location", True, "no location stated — kept for review", verdict.flags),
            verdict,
        )

    if verdict.acceptable:
        return Verdict("location", True, verdict.detail, verdict.flags), verdict

    return Verdict("location", False, verdict.detail, verdict.flags), verdict


# ---- filter 2: comp -------------------------------------------------------


def filter_comp(posting: Posting, config: Config) -> tuple[Verdict, CompRange]:
    """Reject only on a published ceiling below the floor (spec §3 filter 2).

    An unpublished range never rejects — most postings don't publish one, and dropping
    them would gut the digest.
    """
    comp, flags = best_comp(posting.comp, posting.description_text)
    floor = config.filters.comp.reject_below

    if clearly_below(comp, floor):
        return (
            Verdict(
                "comp",
                False,
                f"published ceiling ${comp.high:,} is below the ${floor:,} floor",
                tuple(flags),
            ),
            comp,
        )

    if not comp.published:
        return (
            Verdict(
                "comp",
                True,
                "no published range — kept, comp unresolved",
                (*flags, "comp_unpublished"),
            ),
            comp,
        )

    return Verdict("comp", True, "published range clears the floor", tuple(flags)), comp


# ---- filter 3: seniority --------------------------------------------------


def filter_seniority(posting: Posting, config: Config) -> tuple[Verdict, SeniorityLevel]:
    verdict = classify_seniority(posting.title, config.filters.seniority)

    if verdict.level is SeniorityLevel.UNSTATED:
        # "Value Engineer" states no level; the family and comp will sort it out.
        return (
            Verdict("seniority", True, "level not stated in title", ("seniority_unstated",)),
            verdict.level,
        )

    if verdict.acceptable:
        return Verdict("seniority", True, verdict.detail), verdict.level

    return Verdict("seniority", False, verdict.detail), verdict.level


# ---- filter 4: role family ------------------------------------------------


def filter_role_family(posting: Posting, config: Config) -> tuple[Verdict, RoleVerdict]:
    verdict = classify_role(posting.title, config.roles)

    if verdict.matched:
        return Verdict("role_family", True, verdict.detail), verdict

    if verdict.path is ClassificationPath.AMBIGUOUS:
        # Kept deliberately: the LLM fallback (Phase 4) is what resolves these, and
        # dropping them now would hide the exact roles that need a human read.
        return (
            Verdict("role_family", True, verdict.detail, ("needs_classification",)),
            verdict,
        )

    return Verdict("role_family", False, verdict.detail), verdict


# ---- filter 5: freshness --------------------------------------------------


def filter_freshness(
    posting: Posting, config: Config, *, now: datetime | None = None
) -> Verdict:
    """Age only. Liveness is a network check and lives in the pipeline."""
    stamp = now or utcnow()
    max_age = config.filters.freshness.max_age_days

    if posting.posted_at is None:
        return Verdict("freshness", True, "no posting date — kept for review", ("undated",))

    posted = posting.posted_at
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=stamp.tzinfo)

    age = stamp - posted
    approximate = "posted_at_approximate" in posting.flags

    if age > timedelta(days=max_age):
        if approximate:
            # The date came from updated_at, so "old" is a guess. Say so, still drop it:
            # a req untouched for longer than the window is stale either way.
            return Verdict(
                "freshness",
                False,
                f"last updated {age.days} days ago (no true post date), older than {max_age}",
                ("posted_at_approximate",),
            )
        return Verdict("freshness", False, f"posted {age.days} days ago, older than {max_age}")

    if age < timedelta(0):
        return Verdict("freshness", True, "posted in the future — clock skew", ("future_dated",))

    flags = ("posted_at_approximate",) if approximate else ()
    return Verdict("freshness", True, f"posted {age.days} days ago", flags)


# ---- orchestration --------------------------------------------------------


def apply_filters(posting: Posting, config: Config, *, now: datetime | None = None) -> FilterReport:
    """Run every filter. All of them, always — a full report beats a short-circuit."""
    report = FilterReport()

    location_verdict, location = filter_location(posting, config)
    comp_verdict, comp = filter_comp(posting, config)
    seniority_verdict, level = filter_seniority(posting, config)
    role_verdict, role = filter_role_family(posting, config)
    freshness_verdict = filter_freshness(posting, config, now=now)

    report.verdicts = [
        location_verdict,
        comp_verdict,
        seniority_verdict,
        role_verdict,
        freshness_verdict,
    ]
    report.location = location
    report.comp = comp
    report.role = role
    report.seniority_level = level
    return report
