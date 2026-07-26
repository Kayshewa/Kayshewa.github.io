"""Stage 1 rule-based scoring (spec §7.1).

    Role-family match ......... 30   (family weight × 30)
    Domain/vertical match ..... 25
    Comp meets floor .......... 20   (published ≥floor: 20 | estimated ≥floor: 12 | unknown: 6)
    Location .................. 15   (Houston 15 | remote-US 12 | remote TZ-restricted 7)
    Seniority match ........... 10
    Penalties ................. -15 dev-heavy · -10 travel >50% · -10 clearance

Cheap and deterministic, so it can gate the expensive LLM stage: only ≥60 proceeds.
Every component records why it scored what it did — a score with no explanation is
a number you can't act on.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .classify import SeniorityLevel
from .comp import meets_floor
from .config import Config, SignalSet
from .filters import FilterReport
from .location import LocationKind
from .models import CompSource, Posting

ROLE_POINTS = 30
DOMAIN_POINTS = 25
COMP_POINTS = 20
LOCATION_POINTS = 15
SENIORITY_POINTS = 10

DEV_HEAVY_PENALTY = -15
TRAVEL_PENALTY = -10
CLEARANCE_PENALTY = -10

#: Postings at or above this rule score proceed to the LLM stage (spec §7.1).
LLM_STAGE_THRESHOLD = 60

#: The gate for a posting whose title the rules could not classify.
#:
#: A flat gate quietly excludes exactly the postings Stage 2 exists to judge. An
#: unclassifiable title scores 0/30 on role, so its ceiling is 70 and it needs 60 of
#: those remaining 70 to qualify — near-perfect domain, comp, location, and seniority.
#: In practice a "Principal Consultant" or "Field CTO" with a description full of
#: relevant work lands in the 35-55 band and is never read by anything that could tell
#: what it actually is.
#:
#: 40 is low enough to catch a posting carrying real domain signal and high enough to
#: exclude the ones that are merely undated and unlocated. These stay sorted below
#: clear matches, so a ``--max-llm-calls`` cap spends on certainties first.
AMBIGUOUS_LLM_STAGE_THRESHOLD = 40


def llm_stage_threshold(flags: Sequence[str]) -> int:
    """The Stage 2 gate this posting has to clear, given what the rules could tell."""
    return (
        AMBIGUOUS_LLM_STAGE_THRESHOLD
        if "needs_classification" in flags
        else LLM_STAGE_THRESHOLD
    )


@dataclass(slots=True)
class Component:
    name: str
    points: int
    max_points: int
    detail: str


@dataclass(slots=True)
class ScoreBreakdown:
    """A score plus the reasoning that produced it."""

    components: list[Component] = field(default_factory=list)
    penalties: list[Component] = field(default_factory=list)
    matched_domains: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def subtotal(self) -> int:
        return sum(component.points for component in self.components)

    @property
    def penalty_total(self) -> int:
        return sum(penalty.points for penalty in self.penalties)

    @property
    def total(self) -> int:
        return max(0, min(100, self.subtotal + self.penalty_total))

    @property
    def proceeds_to_llm(self) -> bool:
        return self.total >= llm_stage_threshold(self.flags)

    def explain(self) -> str:
        lines = [
            f"  {c.name:<14} {c.points:>3}/{c.max_points:<3} {c.detail}" for c in self.components
        ]
        lines += [f"  {p.name:<14} {p.points:>3}     {p.detail}" for p in self.penalties]
        lines.append(f"  {'TOTAL':<14} {self.total:>3}/100")
        return "\n".join(lines)


def _haystack(posting: Posting) -> str:
    return f"{posting.title}\n{posting.description_text or ''}".lower()


def _term_present(haystack: str, term: str) -> bool:
    """Word-boundary match so "apm" doesn't fire inside "apmex"."""
    return re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", haystack) is not None


def _count_signals(haystack: str, signals: SignalSet) -> tuple[list[str], list[str]]:
    strong = [term for term in signals.strong if _term_present(haystack, term)]
    weak = [term for term in signals.weak if _term_present(haystack, term)]
    return strong, weak


def score_role(report: FilterReport) -> Component:
    role = report.role
    if role is None or not role.matched:
        detail = "no role-family match" if role is None else role.detail
        return Component("role", 0, ROLE_POINTS, detail)
    points = int(round(role.weight * ROLE_POINTS))
    return Component("role", points, ROLE_POINTS, f"{role.family_label} (weight {role.weight})")


def score_domain(posting: Posting, config: Config, company_relevance: float) -> Component:
    """Domain match from posting text, with a company-level fallback when text is thin.

    A strong term in the *title* is conclusive. In the body, one strong term is good and
    two distinct verticals is better. Weak terms only count in pairs — "energy" alone
    describes half of enterprise software.
    """
    title = posting.title.lower()
    body = _haystack(posting)

    title_hits: list[str] = []
    strong_hits: list[str] = []
    weak_domains: list[str] = []

    for domain in config.domains.domains:
        strong = [term for term in domain.strong if _term_present(body, term)]
        weak = [term for term in domain.weak if _term_present(body, term)]
        if any(_term_present(title, term) for term in domain.strong):
            title_hits.append(domain.label)
        if strong:
            strong_hits.append(domain.label)
        elif len(weak) >= 2:
            weak_domains.append(domain.label)

    matched = title_hits or strong_hits or weak_domains

    if title_hits:
        return Component(
            "domain", DOMAIN_POINTS, DOMAIN_POINTS, f"vertical named in the title: {title_hits[0]}"
        )
    if len(strong_hits) >= 2:
        return Component(
            "domain", 22, DOMAIN_POINTS, f"two verticals in the description: {', '.join(strong_hits[:2])}"
        )
    if strong_hits:
        return Component("domain", 17, DOMAIN_POINTS, f"vertical in the description: {strong_hits[0]}")
    if weak_domains:
        return Component(
            "domain", 9, DOMAIN_POINTS, f"suggestive only: {', '.join(weak_domains[:2])}"
        )

    if posting.description_text is None:
        # No text to judge; fall back to what we know about the employer rather than
        # scoring a real energy role at zero because its ATS omitted the description.
        points = int(round(12 * company_relevance))
        return Component(
            "domain", points, DOMAIN_POINTS, f"no description — employer relevance {company_relevance:.1f}"
        )

    assert not matched
    return Component("domain", 0, DOMAIN_POINTS, "no vertical keywords found")


def score_comp(report: FilterReport, config: Config) -> Component:
    comp = report.comp
    target = config.filters.comp.target_total_comp

    if comp.source is CompSource.UNKNOWN:
        return Component("comp", 6, COMP_POINTS, "not posted")

    clears = meets_floor(comp, target)
    if comp.source is CompSource.PUBLISHED:
        if clears:
            return Component("comp", COMP_POINTS, COMP_POINTS, f"published, reaches ${target:,}")
        return Component("comp", 8, COMP_POINTS, f"published, tops out under ${target:,}")

    if clears:
        return Component("comp", 12, COMP_POINTS, f"estimated at or above ${target:,}")
    return Component("comp", 6, COMP_POINTS, f"estimated below ${target:,}")


def score_location(report: FilterReport) -> Component:
    location = report.location
    if location is None:
        return Component("location", 0, LOCATION_POINTS, "unclassified")

    points = {
        LocationKind.HOUSTON: LOCATION_POINTS,
        LocationKind.REMOTE_US: 12,
        LocationKind.REMOTE_TZ_RESTRICTED: 7,
        LocationKind.UNKNOWN: 6,
    }.get(location.kind, 0)
    return Component("location", points, LOCATION_POINTS, location.detail)


def score_seniority(report: FilterReport) -> Component:
    if report.seniority_level is SeniorityLevel.ACCEPTED:
        return Component("seniority", SENIORITY_POINTS, SENIORITY_POINTS, "target level")
    if report.seniority_level is SeniorityLevel.UNSTATED:
        return Component("seniority", 5, SENIORITY_POINTS, "level not stated in title")
    return Component("seniority", 0, SENIORITY_POINTS, report.seniority_level.value)


def score_penalties(posting: Posting, config: Config) -> list[Component]:
    """Deductions for the things that make a role wrong even when it scores well."""
    haystack = _haystack(posting)
    penalties: list[Component] = []

    strong_dev, weak_dev = _count_signals(haystack, config.domains.dev_heavy_signals)
    if strong_dev or len(weak_dev) >= 3:
        evidence = strong_dev[0] if strong_dev else f"{len(weak_dev)} engineering requirements"
        penalties.append(
            Component("dev_heavy", DEV_HEAVY_PENALTY, 0, f"development ownership: '{evidence}'")
        )

    travel = [term for term in config.domains.travel_heavy_signals if term.lower() in haystack]
    if travel:
        penalties.append(Component("travel", TRAVEL_PENALTY, 0, f"'{travel[0]}'"))

    clearance = [term for term in config.domains.clearance_signals if _term_present(haystack, term)]
    if clearance:
        penalties.append(Component("clearance", CLEARANCE_PENALTY, 0, f"'{clearance[0]}'"))

    return penalties


def rule_score(
    posting: Posting,
    report: FilterReport,
    config: Config,
    *,
    company_relevance: float = 0.5,
) -> ScoreBreakdown:
    """The full Stage 1 score for one posting that has passed the hard filters."""
    breakdown = ScoreBreakdown()
    breakdown.components = [
        score_role(report),
        score_domain(posting, config, company_relevance),
        score_comp(report, config),
        score_location(report),
        score_seniority(report),
    ]
    breakdown.penalties = score_penalties(posting, config)
    breakdown.flags = list(report.flags)
    return breakdown
