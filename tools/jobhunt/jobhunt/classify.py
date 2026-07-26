"""Role-family and seniority classification (spec §4).

Title regex first — fast, deterministic, free. Only genuinely ambiguous titles are
marked for the LLM fallback, and the path taken is recorded so it can be audited.
Sending every posting to an LLM would be slow, expensive, and no more accurate on the
90% of titles that say exactly what they are.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache

from .config import Roles, SeniorityFilter
from .models import RoleFamilyKey


class ClassificationPath(StrEnum):
    TITLE_REGEX = "title_regex"
    AMBIGUOUS = "ambiguous"          # needs the Phase 4 LLM fallback
    NO_MATCH = "no_match"


class SeniorityLevel(StrEnum):
    ACCEPTED = "accepted"
    UNDER_LEVEL = "under_level"      # associate / junior / entry / intern
    OVER_LEVEL = "over_level"        # VP and above
    UNSTATED = "unstated"


@dataclass(frozen=True, slots=True)
class RoleVerdict:
    family_key: str | None
    family_label: str
    weight: float
    path: ClassificationPath
    detail: str

    @property
    def matched(self) -> bool:
        return self.family_key is not None


@dataclass(frozen=True, slots=True)
class SeniorityVerdict:
    level: SeniorityLevel
    detail: str
    matched_term: str | None = None

    @property
    def acceptable(self) -> bool:
        return self.level is SeniorityLevel.ACCEPTED


# Titles that look like a role family but are really something else. Checked before
# the family patterns so "Customer Success Operations Analyst" doesn't read as a CSM.
_TITLE_DISQUALIFIERS = re.compile(
    r"\b(intern|internship|apprentice|analyst\s+i{1,3}\b|coordinator|assistant|"
    r"recruiter|sourcer|executive\s+assistant)\b",
    re.IGNORECASE,
)

# Words that make a title too vague to classify on its own.
_VAGUE_TITLES = re.compile(
    r"^(?:senior|sr\.?|staff|principal|lead|director|manager|head)?\s*"
    r"(?:consultant|specialist|advisor|strategist|generalist|associate)\s*"
    r"(?:,.*)?$",
    re.IGNORECASE,
)


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def classify_role(title: str, roles: Roles) -> RoleVerdict:
    """Match a title against the configured role families, best (lowest) priority first."""
    cleaned = title.strip()

    if _TITLE_DISQUALIFIERS.search(cleaned):
        return RoleVerdict(
            None,
            "none",
            0.0,
            ClassificationPath.NO_MATCH,
            "title names a support/junior function",
        )

    for family in sorted(roles.families, key=lambda f: f.priority):
        for pattern in family.title_patterns:
            if _compile(pattern).search(cleaned):
                return RoleVerdict(
                    family.key,
                    family.label,
                    family.weight,
                    ClassificationPath.TITLE_REGEX,
                    f"title matched {family.key}",
                )

    if _VAGUE_TITLES.match(cleaned):
        return RoleVerdict(
            None,
            "none",
            0.0,
            ClassificationPath.AMBIGUOUS,
            "title too vague to classify — needs description review (LLM fallback, Phase 4)",
        )

    return RoleVerdict(
        None, "none", 0.0, ClassificationPath.NO_MATCH, "no role-family pattern matched"
    )


def classify_seniority(title: str, rules: SeniorityFilter) -> SeniorityVerdict:
    """Level from the title. Over-level (VP+) is as disqualifying as under-level."""
    lowered = f" {title.lower()} "

    def contains(term: str) -> bool:
        return re.search(rf"(?<![a-z]){re.escape(term.lower())}(?![a-z])", lowered) is not None

    accepted = [term for term in rules.accept if contains(term)]
    rejected = [term for term in rules.reject if contains(term)]

    # "Associate Director" and friends are senior roles whose first word is on the
    # reject list; the compound wins over the bare term.
    override = next(
        (phrase for phrase in rules.reject_overrides if phrase.lower() in title.lower()),
        None,
    )
    if override:
        return SeniorityVerdict(
            SeniorityLevel.ACCEPTED, f"'{override}' is a senior compound title", override
        )

    over_level = [term for term in rejected if term in _OVER_LEVEL_TERMS]
    if over_level:
        return SeniorityVerdict(
            SeniorityLevel.OVER_LEVEL, f"'{over_level[0]}' is above target level", over_level[0]
        )

    if rejected:
        return SeniorityVerdict(
            SeniorityLevel.UNDER_LEVEL, f"'{rejected[0]}' is below target level", rejected[0]
        )

    if accepted:
        return SeniorityVerdict(
            SeniorityLevel.ACCEPTED, f"'{accepted[0]}' matches target level", accepted[0]
        )

    return SeniorityVerdict(SeniorityLevel.UNSTATED, "title states no explicit level")


_OVER_LEVEL_TERMS = frozenset(
    {"vp", "vice president", "svp", "evp", "chief", "cto", "ceo", "coo", "president"}
)


def family_weight(verdict: RoleVerdict, roles: Roles) -> float:
    """Weight for scoring; unmatched families contribute nothing."""
    if not verdict.matched:
        return 0.0
    for family in roles.families:
        if family.key == verdict.family_key:
            return family.weight
    return 0.0


def is_deprioritized(verdict: RoleVerdict) -> bool:
    return verdict.family_key == RoleFamilyKey.DEPRIORITIZED_TECHNICAL
