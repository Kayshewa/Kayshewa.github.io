from __future__ import annotations

import pytest

from jobhunt.comp import best_comp, clearly_below, meets_floor, parse_comp, render
from jobhunt.models import CompRange, CompSource


@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        ("$180,000 - $240,000 USD", 180000, 240000),
        ("The base salary range is $180,000 to $240,000.", 180000, 240000),
        ("$180,000–$240,000", 180000, 240000),
        ("$180,000—$240,000", 180000, 240000),
        ("Salary: 180,000 - 240,000 USD", 180000, 240000),
        ("$180K - $240K", 180000, 240000),
        ("$180k-$240k", 180000, 240000),
        ("Pay range: $195,500 - $263,750", 195500, 263750),
        # reversed bounds still resolve sensibly
        ("$240,000 - $180,000", 180000, 240000),
    ],
)
def test_parses_published_ranges(text: str, low: int, high: int) -> None:
    parsed = parse_comp(text)
    assert parsed.comp is not None
    assert parsed.comp.low == low
    assert parsed.comp.high == high
    assert parsed.comp.source is CompSource.PUBLISHED


def test_widest_range_wins_across_geo_tiers() -> None:
    text = (
        "Zone A: $200,000 - $250,000. Zone B: $180,000 - $225,000. "
        "Zone C: $190,000 - $240,000."
    )
    parsed = parse_comp(text)
    assert parsed.comp is not None
    assert parsed.comp.low == 180000
    assert parsed.comp.high == 250000


@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        ("Compensation up to $240,000 annually.", 0, 240000),
        ("Starting at $210,000 for this role.", 210000, None),
        ("Base salary of $225,000.", 225000, None),
    ],
)
def test_parses_single_bounded_figures(text: str, low: int, high: int | None) -> None:
    parsed = parse_comp(text)
    assert parsed.comp is not None
    assert parsed.comp.high == high
    if low:
        assert parsed.comp.low == low


@pytest.mark.parametrize(
    "text",
    [
        "$55.00 - $75.00 per hour",
        "$60 - $85 / hr",
        "Hourly rate: $70.00 to $95.00",
        "$18,000 - $22,000 per month",
    ],
)
def test_refuses_to_annualize_non_annual_rates(text: str) -> None:
    """Annualizing an hourly rate is arithmetic on an assumption. Refuse instead."""
    parsed = parse_comp(text)
    assert parsed.comp is None
    assert "comp_non_annual_unit" in parsed.flags


@pytest.mark.parametrize(
    "text",
    [
        "You will own a quota of $2,000,000 - $3,000,000 annually.",
        "We grew ARR from $50,000,000 to $120,000,000.",
        "Manage a portfolio of $400,000 - $900,000 in contract value.",
        "401(k) match up to $12,000.",
        "Annual wellness stipend of $1,200 - $2,400.",
    ],
)
def test_ignores_money_that_is_not_this_salary(text: str) -> None:
    parsed = parse_comp(text)
    assert parsed.comp is None


@pytest.mark.parametrize("text", ["", None, "No compensation information provided.", "Great pay!"])
def test_no_range_found(text: str | None) -> None:
    parsed = parse_comp(text)
    assert parsed.comp is None
    assert not parsed.found


def test_implausible_figures_rejected() -> None:
    assert parse_comp("$5 - $12").comp is None
    assert parse_comp("$5,000,000 - $9,000,000").comp is None


def test_currency_is_read_when_stated() -> None:
    parsed = parse_comp("CAD 190,000 - 240,000")
    assert parsed.comp is not None
    assert parsed.comp.currency == "CAD"


def test_structured_field_beats_text() -> None:
    structured = CompRange(low=210000, high=260000, source=CompSource.PUBLISHED)
    comp, flags = best_comp(structured, "Somewhere the text says $100,000 - $120,000")
    assert comp.low == 210000
    assert flags == []


def test_text_used_when_structured_missing() -> None:
    comp, _ = best_comp(CompRange(), "The range for this role is $200,000 - $250,000 USD.")
    assert comp.low == 200000
    assert comp.source is CompSource.PUBLISHED


def test_existing_estimate_survives_when_the_text_has_nothing() -> None:
    """An upstream estimate must not be silently discarded (Phase 4 attaches these)."""
    estimate = CompRange(low=220000, high=280000, source=CompSource.ESTIMATED)
    comp, _ = best_comp(estimate, "No pay information in this posting.")
    assert comp.low == 220000
    assert comp.source is CompSource.ESTIMATED


def test_published_text_overrides_an_estimate() -> None:
    estimate = CompRange(low=180000, high=200000, source=CompSource.ESTIMATED)
    comp, _ = best_comp(estimate, "The range for this role is $230,000 - $270,000.")
    assert comp.low == 230000
    assert comp.source is CompSource.PUBLISHED


def test_unknown_when_neither_source_has_a_range() -> None:
    comp, _ = best_comp(CompRange(), "No pay information here.")
    assert comp.source is CompSource.UNKNOWN
    assert comp.low is None


@pytest.mark.parametrize(
    ("comp", "expected"),
    [
        (CompRange(low=200000, high=260000), True),
        (CompRange(low=150000, high=220000), True),
        (CompRange(low=150000, high=200000), False),
        (CompRange(low=230000), True),
        (CompRange(), False),
    ],
)
def test_meets_floor_uses_the_upper_bound(comp: CompRange, expected: bool) -> None:
    assert meets_floor(comp, 220000) is expected


def test_clearly_below_needs_a_published_ceiling() -> None:
    published = CompRange(low=120000, high=150000, source=CompSource.PUBLISHED)
    estimated = CompRange(low=120000, high=150000, source=CompSource.ESTIMATED)
    assert clearly_below(published, 190000) is True
    assert clearly_below(estimated, 190000) is False      # an estimate never rejects
    assert clearly_below(CompRange(), 190000) is False    # nor does silence


@pytest.mark.parametrize(
    ("comp", "expected"),
    [
        (CompRange(low=200000, high=260000, source=CompSource.PUBLISHED), "$200K–$260K"),
        (CompRange(low=200000, high=260000, source=CompSource.ESTIMATED), "$200K–$260K [est.]"),
        (CompRange(high=240000, source=CompSource.PUBLISHED), "up to $240K"),
        (CompRange(low=210000, source=CompSource.PUBLISHED), "$210K+"),
        (CompRange(low=195500, high=263750, source=CompSource.PUBLISHED), "$195,500–$263,750"),
        (CompRange(), "comp not posted"),
    ],
)
def test_render_marks_estimates(comp: CompRange, expected: str) -> None:
    assert render(comp) == expected


def test_render_never_hides_a_non_usd_currency() -> None:
    comp = CompRange(low=200000, high=260000, currency="CAD", source=CompSource.PUBLISHED)
    assert "CAD" in render(comp)
