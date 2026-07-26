from __future__ import annotations

import pytest

from jobhunt.config import Config
from jobhunt.location import LocationKind, classify_location


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        # --- the spec's named cases -------------------------------------
        ("Remote (US)", LocationKind.REMOTE_US),
        ("Remote - PST only", LocationKind.REMOTE_TZ_RESTRICTED),
        ("Houston, TX (Hybrid)", LocationKind.HOUSTON),
        # --- home metro --------------------------------------------------
        ("Houston, TX", LocationKind.HOUSTON),
        ("Houston, Texas, United States", LocationKind.HOUSTON),
        ("The Woodlands, TX", LocationKind.HOUSTON),
        ("Sugar Land, TX", LocationKind.HOUSTON),
        ("Baytown", LocationKind.HOUSTON),
        ("Houston, TX (On-site)", LocationKind.HOUSTON),
        ("Remote - Houston, TX", LocationKind.HOUSTON),
        # --- remote US ---------------------------------------------------
        ("Remote", LocationKind.REMOTE_US),
        ("Remote - United States", LocationKind.REMOTE_US),
        ("Remote (USA)", LocationKind.REMOTE_US),
        ("US - Remote", LocationKind.REMOTE_US),
        ("Work From Home", LocationKind.REMOTE_US),
        ("Remote, nationwide", LocationKind.REMOTE_US),
        ("Remote - Central Time", LocationKind.REMOTE_US),
        ("Remote (CST preferred)", LocationKind.REMOTE_US),
        # --- remote but timezone-pinned ----------------------------------
        ("Remote - EST only", LocationKind.REMOTE_TZ_RESTRICTED),
        ("Remote (Pacific timezone)", LocationKind.REMOTE_TZ_RESTRICTED),
        ("Remote - Eastern or Mountain", LocationKind.REMOTE_TZ_RESTRICTED),
        # --- remote outside the US ---------------------------------------
        ("Remote - EMEA", LocationKind.REMOTE_NON_US),
        ("Remote (Canada)", LocationKind.REMOTE_NON_US),
        ("Remote - India", LocationKind.REMOTE_NON_US),
        ("Remote, Europe", LocationKind.REMOTE_NON_US),
        # --- on-site / hybrid elsewhere ----------------------------------
        ("Austin, TX (Hybrid)", LocationKind.HYBRID_ELSEWHERE),
        ("San Francisco, CA", LocationKind.ONSITE_ELSEWHERE),
        ("New York, NY - Hybrid", LocationKind.HYBRID_ELSEWHERE),
        ("Oslo, Norway", LocationKind.ONSITE_ELSEWHERE),
        ("London, United Kingdom", LocationKind.ONSITE_ELSEWHERE),
    ],
)
def test_classify_location(raw: str, kind: LocationKind, config: Config) -> None:
    assert classify_location(raw, config.filters.location).kind is kind


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_missing_location_is_unknown_not_rejected(raw: str | None, config: Config) -> None:
    verdict = classify_location(raw, config.filters.location)
    assert verdict.kind is LocationKind.UNKNOWN
    assert "location_unstated" in verdict.flags


def test_timezone_restriction_is_flagged(config: Config) -> None:
    verdict = classify_location("Remote - PST only", config.filters.location)
    assert "timezone_restricted" in verdict.flags
    assert verdict.acceptable          # kept, not dropped


def test_central_timezone_is_not_a_restriction(config: Config) -> None:
    verdict = classify_location("Remote (CST)", config.filters.location)
    assert verdict.kind is LocationKind.REMOTE_US
    assert "timezone_restricted" not in verdict.flags


@pytest.mark.parametrize(
    ("raw", "acceptable"),
    [
        ("Houston, TX", True),
        ("Remote (US)", True),
        ("Remote - PST only", True),
        ("Austin, TX (Hybrid)", False),
        ("Remote - EMEA", False),
        ("Berlin, Germany", False),
    ],
)
def test_acceptability(raw: str, acceptable: bool, config: Config) -> None:
    assert classify_location(raw, config.filters.location).acceptable is acceptable


def test_detail_explains_the_verdict(config: Config) -> None:
    verdict = classify_location("Remote - PST only", config.filters.location)
    assert "pst" in verdict.detail.lower()
