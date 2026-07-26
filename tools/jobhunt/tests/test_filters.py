from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from jobhunt.config import Config
from jobhunt.filters import (
    apply_filters,
    filter_comp,
    filter_freshness,
    filter_location,
    filter_role_family,
    filter_seniority,
)
from jobhunt.models import CompRange, CompSource, Posting

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def posting(**overrides: object) -> Posting:
    defaults: dict[str, object] = {
        "id": "a" * 64,
        "company": "Example Corp",
        "title": "Principal Value Engineer",
        "normalized_title": "principal value engineer",
        "location": "Houston, TX",
        "url": "https://boards.greenhouse.io/examplecorp/jobs/1",
        "source": "greenhouse",
        "external_id": "1",
        "posted_at": NOW - timedelta(days=5),
        "first_seen": NOW,
        "last_seen": NOW,
        "description_text": "Partner with oil & gas operators on value realization.",
    }
    defaults.update(overrides)
    return Posting.model_validate(defaults)


# ---- filter 1: location --------------------------------------------------


@pytest.mark.parametrize(
    ("location", "passes"),
    [
        ("Houston, TX", True),
        ("Houston, TX (Hybrid)", True),
        ("Remote (US)", True),
        ("Remote - PST only", True),
        ("Austin, TX (Hybrid)", False),
        ("San Francisco, CA", False),
        ("Remote - EMEA", False),
        ("London, United Kingdom", False),
    ],
)
def test_location_filter(location: str, passes: bool, config: Config) -> None:
    verdict, _ = filter_location(posting(location=location), config)
    assert verdict.passed is passes


def test_missing_location_is_kept_for_review(config: Config) -> None:
    verdict, _ = filter_location(posting(location=None), config)
    assert verdict.passed
    assert "location_unstated" in verdict.flags


def test_timezone_restriction_passes_but_flags(config: Config) -> None:
    verdict, _ = filter_location(posting(location="Remote - PST only"), config)
    assert verdict.passed
    assert "timezone_restricted" in verdict.flags


# ---- filter 2: comp ------------------------------------------------------


def test_published_ceiling_below_floor_rejects(config: Config) -> None:
    low_comp = CompRange(low=120000, high=150000, source=CompSource.PUBLISHED)
    verdict, _ = filter_comp(posting(comp=low_comp), config)
    assert not verdict.passed
    assert "150,000" in verdict.reason


def test_published_range_clearing_the_floor_passes(config: Config) -> None:
    good = CompRange(low=200000, high=260000, source=CompSource.PUBLISHED)
    verdict, comp = filter_comp(posting(comp=good), config)
    assert verdict.passed
    assert comp.high == 260000


def test_unpublished_comp_never_rejects(config: Config) -> None:
    """Most postings don't publish a range; dropping them would gut the digest."""
    verdict, comp = filter_comp(posting(description_text="No pay details here."), config)
    assert verdict.passed
    assert "comp_unpublished" in verdict.flags
    assert comp.source is CompSource.UNKNOWN


def test_comp_is_parsed_from_a_pay_transparency_block(config: Config) -> None:
    text = "About the role...\n\nThe base salary range for this position is $210,000 - $260,000 USD."
    verdict, comp = filter_comp(posting(description_text=text), config)
    assert verdict.passed
    assert comp.low == 210000
    assert comp.source is CompSource.PUBLISHED


def test_borderline_range_straddling_the_floor_passes(config: Config) -> None:
    """$180-240K tops out above the reject floor, so it survives to scoring."""
    text = "Compensation: $180,000 - $240,000 USD"
    verdict, comp = filter_comp(posting(description_text=text), config)
    assert verdict.passed
    assert comp.high == 240000


def test_hourly_rate_does_not_become_a_salary(config: Config) -> None:
    verdict, comp = filter_comp(posting(description_text="$85.00 - $110.00 per hour"), config)
    assert verdict.passed
    assert comp.source is CompSource.UNKNOWN
    assert "comp_non_annual_unit" in verdict.flags


# ---- filter 3: seniority -------------------------------------------------


@pytest.mark.parametrize(
    ("title", "passes"),
    [
        ("Senior Manager, Customer Success", True),
        ("Principal Value Engineer", True),
        ("Director, Industry Solutions", True),
        ("Staff Technical Program Manager", True),
        ("Associate Director, Customer Success", True),
        ("Junior Value Engineer", False),
        ("Associate Solutions Consultant", False),
        ("Customer Success Intern", False),
        ("VP of Customer Success", False),
        ("Chief Customer Officer", False),
    ],
)
def test_seniority_filter(title: str, passes: bool, config: Config) -> None:
    verdict, _ = filter_seniority(posting(title=title), config)
    assert verdict.passed is passes


def test_unstated_seniority_is_kept(config: Config) -> None:
    verdict, _ = filter_seniority(posting(title="Value Engineer"), config)
    assert verdict.passed
    assert "seniority_unstated" in verdict.flags


# ---- filter 4: role family -----------------------------------------------


@pytest.mark.parametrize(
    ("title", "passes"),
    [
        ("Principal Value Engineer", True),
        ("Enterprise Customer Success Manager", True),
        ("Senior Technical Program Manager", True),
        ("Solutions Architect", True),          # de-prioritized, but still a match
        ("Software Engineer II", False),
        ("Data Scientist", False),
        ("Warehouse Operator", False),
    ],
)
def test_role_family_filter(title: str, passes: bool, config: Config) -> None:
    verdict, _ = filter_role_family(posting(title=title), config)
    assert verdict.passed is passes


def test_ambiguous_title_is_kept_and_flagged(config: Config) -> None:
    verdict, role = filter_role_family(posting(title="Senior Consultant"), config)
    assert verdict.passed
    assert "needs_classification" in verdict.flags
    assert not role.matched


# ---- filter 5: freshness -------------------------------------------------


@pytest.mark.parametrize(
    ("age_days", "passes"),
    [(0, True), (1, True), (30, True), (45, True), (46, False), (120, False)],
)
def test_freshness_window(age_days: int, passes: bool, config: Config) -> None:
    stale = posting(posted_at=NOW - timedelta(days=age_days))
    assert filter_freshness(stale, config, now=NOW).passed is passes


def test_undated_posting_is_kept(config: Config) -> None:
    verdict = filter_freshness(posting(posted_at=None), config, now=NOW)
    assert verdict.passed
    assert "undated" in verdict.flags


def test_approximate_date_says_so_when_rejecting(config: Config) -> None:
    """A date taken from updated_at must not masquerade as a posting date."""
    old = posting(posted_at=NOW - timedelta(days=90), flags=["posted_at_approximate"])
    verdict = filter_freshness(old, config, now=NOW)
    assert not verdict.passed
    assert "no true post date" in verdict.reason


def test_future_dated_posting_is_kept(config: Config) -> None:
    verdict = filter_freshness(posting(posted_at=NOW + timedelta(days=2)), config, now=NOW)
    assert verdict.passed
    assert "future_dated" in verdict.flags


def test_naive_timestamp_does_not_crash(config: Config) -> None:
    naive = posting(posted_at=datetime(2026, 7, 20, 12, 0))
    assert filter_freshness(naive, config, now=NOW).passed


# ---- orchestration -------------------------------------------------------


def test_apply_filters_runs_everything_even_after_a_failure(config: Config) -> None:
    """A full report beats a short-circuit — you want every reason, not the first."""
    bad = posting(title="Junior Data Scientist", location="Berlin, Germany")
    report = apply_filters(bad, config, now=NOW)
    assert len(report.verdicts) == 5
    assert not report.passed
    assert len(report.rejections) >= 3


def test_apply_filters_passes_a_good_posting(config: Config) -> None:
    report = apply_filters(posting(), config, now=NOW)
    assert report.passed
    assert report.rejection_reason is None
    assert report.role is not None and report.role.matched
    assert report.location is not None


def test_rejection_reason_names_the_filter(config: Config) -> None:
    report = apply_filters(posting(location="Berlin, Germany"), config, now=NOW)
    assert report.rejection_reason is not None
    assert report.rejection_reason.startswith("location:")


def test_flags_are_collected_without_duplicates(config: Config) -> None:
    report = apply_filters(
        posting(location="Remote - PST only", description_text="No pay info.", title="Value Engineer"),
        config,
        now=NOW,
    )
    assert report.flags == list(dict.fromkeys(report.flags))
    assert "timezone_restricted" in report.flags
    assert "comp_unpublished" in report.flags
