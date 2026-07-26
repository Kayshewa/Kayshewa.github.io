"""Compensation parsing.

This module only ever reports what an employer *published*. It never infers, never
annualizes, never fills in a missing bound. Estimation is a separate, explicitly
labelled path (Phase 4) — the rule here is that a number printed without ``[est.]``
came verbatim from the posting.

Deliberately conservative: an unrecognized format returns ``None`` rather than a
best guess. A missed range costs one role's score; a wrong range costs a real
opportunity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import CompRange, CompSource

# Anything below this as an annual figure is almost certainly not a salary
# (equity counts, headcounts, "$500 wellness stipend").
MIN_PLAUSIBLE_ANNUAL = 40_000
MAX_PLAUSIBLE_ANNUAL = 2_000_000

# "$180,000", "180,000", "$180K", "180k", "$1,80,000" (no — rejected by the comma rule)
_AMOUNT = r"\$?\s*(\d{1,3}(?:,\d{3})+|\d{2,7}(?:\.\d+)?)\s*([kK])?"

# A range: two amounts joined by a dash, "to", or an en/em dash.
_RANGE = re.compile(
    rf"{_AMOUNT}\s*(?:-|–|—|to|through|\.\.\.)\s*{_AMOUNT}",
)

# A single figure introduced by range-ish language ("up to $240,000", "from $180K").
_SINGLE = re.compile(
    rf"(?:up\s+to|from|starting\s+at|base\s+salary\s+of|at\s+least)\s+{_AMOUNT}",
    re.IGNORECASE,
)

# Hourly and other non-annual units. If one of these sits within this many characters
# of a matched figure, we refuse the match rather than annualizing a guess.
# The slash forms need their own branch: "\b" cannot match between a space and "/",
# so folding "/hr" into a \b-anchored alternation silently disables it.
_NON_ANNUAL = re.compile(
    r"(?:\b(?:per\s+hour|hourly|an\s+hour|per\s+month|monthly|per\s+day|daily|"
    r"per\s+week|weekly|per\s+unit|per\s+share)\b"
    r"|/\s*(?:hour|hr|month|mo|day|week|wk)\b)",
    re.IGNORECASE,
)
_UNIT_PROXIMITY = 40

# Contexts that look like money but are not this job's salary.
_DISQUALIFYING_CONTEXT = re.compile(
    r"\b(?:revenue|arr|funding|raised|valuation|market\s+cap|quota|budget|portfolio|"
    r"savings|book\s+of\s+business|contract\s+value|deal\s+size|pipeline\s+of|"
    r"401\(k\)|401k\s+match|stipend|reimbursement|tuition)\b",
    re.IGNORECASE,
)
_CONTEXT_WINDOW = 90

_CURRENCY = re.compile(r"\b(USD|CAD|EUR|GBP)\b")


@dataclass(frozen=True, slots=True)
class CompParse:
    """What a parse attempt found, including why it refused."""

    comp: CompRange | None
    reason: str
    flags: tuple[str, ...] = ()

    @property
    def found(self) -> bool:
        return self.comp is not None


def _to_dollars(number: str, k_suffix: str | None) -> int | None:
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    if k_suffix:
        value *= 1_000
    # A bare "180" in a salary context means $180K; a bare "1800" does not.
    elif value < 1_000 and value >= 40:
        value *= 1_000
    return int(round(value))


def _plausible(value: int) -> bool:
    return MIN_PLAUSIBLE_ANNUAL <= value <= MAX_PLAUSIBLE_ANNUAL


def _near(text: str, start: int, end: int, pattern: re.Pattern[str], window: int) -> bool:
    lo = max(0, start - window)
    hi = min(len(text), end + window)
    return bool(pattern.search(text[lo:hi]))


def parse_comp(text: str | None) -> CompParse:
    """Find a published salary range in free text (a pay-transparency block, usually).

    Returns the *widest* plausible range found, on the reasoning that a posting listing
    several geo-tiered ranges is offering somewhere inside their union.
    """
    if not text:
        return CompParse(None, "no text to parse")

    candidates: list[tuple[int, int | None]] = []
    saw_non_annual = False
    saw_disqualified = False

    for match in _RANGE.finditer(text):
        low = _to_dollars(match.group(1), match.group(2))
        high = _to_dollars(match.group(3), match.group(4))
        if low is None or high is None:
            continue
        if _near(text, match.start(), match.end(), _NON_ANNUAL, _UNIT_PROXIMITY):
            saw_non_annual = True
            continue
        if _near(text, match.start(), match.end(), _DISQUALIFYING_CONTEXT, _CONTEXT_WINDOW):
            saw_disqualified = True
            continue
        if low > high:
            low, high = high, low
        if not (_plausible(low) and _plausible(high)):
            continue
        candidates.append((low, high))

    if not candidates:
        for match in _SINGLE.finditer(text):
            value = _to_dollars(match.group(1), match.group(2))
            if value is None or not _plausible(value):
                continue
            if _near(text, match.start(), match.end(), _NON_ANNUAL, _UNIT_PROXIMITY):
                saw_non_annual = True
                continue
            if _near(text, match.start(), match.end(), _DISQUALIFYING_CONTEXT, _CONTEXT_WINDOW):
                saw_disqualified = True
                continue
            phrase = match.group(0).lower()
            if phrase.startswith("up to"):
                candidates.append((0, value))
            else:
                candidates.append((value, None))

    if not candidates:
        flags: list[str] = []
        reason = "no published range found"
        if saw_non_annual:
            flags.append("comp_non_annual_unit")
            reason = "figures found but quoted per hour/month — not annualized"
        if saw_disqualified:
            flags.append("comp_context_ambiguous")
            reason = "figures found but in a non-salary context (quota, ARR, stipend)"
        return CompParse(None, reason, tuple(flags))

    lows = [low for low, _ in candidates if low > 0]
    highs = [high for _, high in candidates if high is not None]
    currency_match = _CURRENCY.search(text)

    return CompParse(
        CompRange(
            low=min(lows) if lows else None,
            high=max(highs) if highs else None,
            currency=currency_match.group(1) if currency_match else "USD",
            source=CompSource.PUBLISHED,
        ),
        "published range parsed from posting text",
    )


def best_comp(structured: CompRange, description: str | None) -> tuple[CompRange, list[str]]:
    """Resolve comp per spec §7.3 priority order.

    (1) a structured field the ATS published, (2) a range in the posting's
    pay-transparency text, (3) unknown — never a guess.
    """
    if structured.published:
        return structured, []

    parsed = parse_comp(description)
    if parsed.comp is not None:
        return parsed.comp, list(parsed.flags)

    # An estimate already attached upstream (Phase 4) outranks nothing at all — but
    # only after the posting's own text has had its chance to override it.
    if structured.low is not None or structured.high is not None:
        return structured, list(parsed.flags)

    return CompRange(source=CompSource.UNKNOWN), list(parsed.flags)


def meets_floor(comp: CompRange, target: int) -> bool:
    """True when the range could plausibly reach the target total comp.

    The upper bound is what matters: a posted $180-240K base can clear a $220K target,
    and a posted base is only part of total comp.
    """
    if comp.high is not None:
        return comp.high >= target
    if comp.low is not None:
        return comp.low >= target
    return False


def clearly_below(comp: CompRange, floor: int) -> bool:
    """True only when the employer published a ceiling under the floor (spec §3 filter 2).

    An unpublished range is never "clearly below" anything.
    """
    if not comp.published or comp.high is None:
        return False
    return comp.high < floor


def render(comp: CompRange) -> str:
    """Human-readable comp, with ``[est.]`` on anything not published by the employer."""
    if comp.low is None and comp.high is None:
        return "comp not posted"

    def money(value: int) -> str:
        return f"${value / 1000:.0f}K" if value % 1000 == 0 else f"${value:,}"

    if comp.low is not None and comp.high is not None:
        body = f"{money(comp.low)}–{money(comp.high)}"
    elif comp.high is not None:
        body = f"up to {money(comp.high)}"
    else:
        assert comp.low is not None
        body = f"{money(comp.low)}+"

    suffix = "" if comp.source is CompSource.PUBLISHED else " [est.]"
    currency = "" if comp.currency == "USD" else f" {comp.currency}"
    return f"{body}{currency}{suffix}"
