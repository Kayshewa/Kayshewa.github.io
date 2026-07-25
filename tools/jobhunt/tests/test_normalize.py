from __future__ import annotations

from datetime import datetime, timezone

import pytest

from jobhunt.models import Company, CompRange, CompSource, RawPosting
from jobhunt.normalize import (
    html_to_text,
    normalize_location,
    normalize_title,
    posting_id,
    to_posting,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Senior Customer Success Manager", "senior customer success manager"),
        ("Sr. Customer Success Manager", "senior customer success manager"),
        ("Sr Customer Success Manager", "senior customer success manager"),
        ("SENIOR CUSTOMER SUCCESS MANAGER", "senior customer success manager"),
        # req numbers in every shape boards use
        ("Principal Value Engineer (R-2291)", "principal value engineer"),
        ("Principal Value Engineer #48213", "principal value engineer"),
        ("Principal Value Engineer - Req 12345", "principal value engineer"),
        ("Principal Value Engineer [JR0092211]", "principal value engineer"),
        # trailing locations, including stacked ones
        ("Value Engineer - Houston, TX", "value engineer"),
        ("Value Engineer — Remote (US)", "value engineer"),
        ("Value Engineer | Remote", "value engineer"),
        ("Value Engineer - Houston, TX - Remote", "value engineer"),
        ("Value Engineer, Austin, TX", "value engineer"),
        # abbreviations
        ("Sr. Program Mgr, Industrial AI", "senior program manager industrial ai"),
        ("Dir. of Customer Success", "director of customer success"),
        # punctuation and whitespace
        ("Staff  TPM,   Grid   Deployments", "staff tpm grid deployments"),
    ],
)
def test_normalize_title(raw: str, expected: str) -> None:
    assert normalize_title(raw) == expected


def test_normalize_title_keeps_meaningful_geography() -> None:
    """A region that is part of the role, not a posting-location suffix, must survive."""
    assert "emea" in normalize_title("Customer Success Director, EMEA")


def test_same_req_on_two_boards_collapses() -> None:
    left = posting_id("Example Corp", "Sr. Customer Success Manager - Remote (US)", "Remote - United States")
    right = posting_id("Example Corp", "Senior Customer Success Manager (R-2304)", "Remote (USA)")
    assert left == right


def test_different_roles_do_not_collapse() -> None:
    csm = posting_id("Example Corp", "Senior Customer Success Manager", "Houston, TX")
    value = posting_id("Example Corp", "Senior Value Engineer", "Houston, TX")
    assert csm != value


def test_same_title_different_city_does_not_collapse() -> None:
    houston = posting_id("Example Corp", "Senior Value Engineer", "Houston, TX")
    austin = posting_id("Example Corp", "Senior Value Engineer", "Austin, TX")
    assert houston != austin


def test_same_title_different_company_does_not_collapse() -> None:
    assert posting_id("Cognite", "Value Engineer", "Houston, TX") != posting_id(
        "Seeq", "Value Engineer", "Houston, TX"
    )


def test_posting_id_is_stable() -> None:
    first = posting_id("Example Corp", "Senior Value Engineer", "Houston, TX")
    second = posting_id("example corp ", " Senior Value Engineer", "Houston,  TX")
    assert first == second
    assert len(first) == 64


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Houston, TX  ", "Houston, TX"),
        ("Remote  -  United States", "Remote - United States"),
        (None, None),
        ("   ", None),
        (",Houston, TX,", "Houston, TX"),
    ],
)
def test_normalize_location(raw: str | None, expected: str | None) -> None:
    assert normalize_location(raw) == expected


def test_html_to_text_unwraps_markup_and_entities() -> None:
    html = "<p><strong>About</strong></p><ul><li>Oil &amp; gas</li><li>Travel 25%</li></ul>"
    text = html_to_text(html)
    assert text is not None
    assert "Oil & gas" in text
    assert "<" not in text
    assert text.splitlines() == ["About", "Oil & gas", "Travel 25%"]


def test_html_to_text_handles_none_and_empty() -> None:
    assert html_to_text(None) is None
    assert html_to_text("<p></p>") is None


def test_html_to_text_numeric_entities() -> None:
    assert html_to_text("<p>caf&#233;</p>") == "café"


def test_to_posting_maps_fields(example_company: Company) -> None:
    now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
    raw = RawPosting(
        source="greenhouse",
        company="Example Corp",
        external_id="4100001",
        title="Principal Value Engineer, Energy",
        location="  Houston, TX ",
        url="https://boards.greenhouse.io/examplecorp/jobs/4100001",
        description_html="<p>Work with oil &amp; gas operators.</p>",
        posted_at=datetime(2026, 7, 10, tzinfo=timezone.utc),
        comp=CompRange(low=210000, high=260000, source=CompSource.PUBLISHED),
    )

    posting = to_posting(raw, example_company, now=now)

    assert posting.company == "Example Corp"
    assert posting.location == "Houston, TX"
    assert posting.normalized_title == "principal value engineer energy"
    assert posting.description_text == "Work with oil & gas operators."
    assert posting.first_seen == now == posting.last_seen
    assert posting.comp.published
    assert posting.flags == []
    assert posting.company_token_verified


def test_unverified_company_flags_every_posting(unverified_company: Company) -> None:
    raw = RawPosting(
        source="greenhouse",
        company="Example Corp",
        external_id="1",
        title="Value Engineer",
        url="https://boards.greenhouse.io/examplecorp/jobs/1",
    )
    posting = to_posting(raw, unverified_company)
    assert "unverified_source" in posting.flags
    assert not posting.company_token_verified


def test_missing_comp_is_unknown_not_zero(example_company: Company) -> None:
    raw = RawPosting(
        source="greenhouse",
        company="Example Corp",
        external_id="1",
        title="Value Engineer",
        url="https://boards.greenhouse.io/examplecorp/jobs/1",
    )
    posting = to_posting(raw, example_company)
    assert posting.comp.source is CompSource.UNKNOWN
    assert posting.comp.low is None
    assert posting.comp.high is None
    assert not posting.comp.published
