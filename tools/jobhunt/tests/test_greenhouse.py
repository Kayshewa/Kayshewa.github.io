from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from jobhunt.http import HttpClient
from jobhunt.models import ATS, Company, CompSource
from jobhunt.sources.greenhouse import GreenhouseAdapter
from jobhunt.sources.base import SourceDegraded, SourceError

from .conftest import fixture

JOBS_URL = "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs"
BOARD_URL = "https://boards-api.greenhouse.io/v1/boards/examplecorp"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


def mock_jobs(payload: Any) -> respx.Route:
    return respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=payload))


@respx.mock
def test_fetch_returns_every_job(http: HttpClient, example_company: Company) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    postings = GreenhouseAdapter(http).fetch(example_company)
    assert len(postings) == 5
    assert all(p.source == "greenhouse" for p in postings)
    assert all(p.company == "Example Corp" for p in postings)


@respx.mock
def test_requests_content(http: HttpClient, example_company: Company) -> None:
    route = mock_jobs(fixture("greenhouse_jobs.json"))
    GreenhouseAdapter(http).fetch(example_company)
    assert route.calls[0].request.url.params["content"] == "true"


@respx.mock
def test_maps_core_fields(http: HttpClient, example_company: Company) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[0]

    assert posting.external_id == "4100001"
    assert posting.title == "Principal Value Engineer, Energy"
    assert posting.location == "Houston, TX"
    assert posting.url == "https://boards.greenhouse.io/examplecorp/jobs/4100001"
    assert posting.departments == ["Value Engineering"]
    assert posting.offices == ["Houston"]
    assert posting.posted_at is not None
    assert posting.posted_at.date().isoformat() == "2026-07-10"


@respx.mock
def test_double_encoded_content_is_unescaped_to_html(
    http: HttpClient, example_company: Company
) -> None:
    """Greenhouse returns `content` HTML-escaped; one unescape pass makes it HTML."""
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[0]
    assert posting.description_html is not None
    assert "<strong>About the role</strong>" in posting.description_html
    assert "&lt;p&gt;" not in posting.description_html
    # Entities inside the escaped payload survive as entities for the normalizer.
    assert "oil &amp; gas" in posting.description_html


@respx.mock
def test_published_pay_range_is_read_in_dollars(
    http: HttpClient, example_company: Company
) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[0]
    assert posting.comp is not None
    assert posting.comp.low == 210000
    assert posting.comp.high == 260000
    assert posting.comp.currency == "USD"
    assert posting.comp.source is CompSource.PUBLISHED


@respx.mock
def test_absent_pay_range_is_none_not_zero(http: HttpClient, example_company: Company) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    postings = GreenhouseAdapter(http).fetch(example_company)
    assert postings[1].comp is None  # pay_input_ranges: []
    assert postings[2].comp is None  # field absent entirely


@respx.mock
def test_open_ended_range_keeps_the_bound_it_has(
    http: HttpClient, example_company: Company
) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[3]
    assert posting.comp is not None
    assert posting.comp.low == 195000
    assert posting.comp.high is None


@respx.mock
def test_missing_first_published_falls_back_and_says_so(
    http: HttpClient, example_company: Company
) -> None:
    """updated_at is not a posting date — freshness filtering must know it's a guess."""
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[3]
    assert posting.posted_at is not None
    assert posting.posted_at.date().isoformat() == "2026-07-22"
    assert posting.raw["posted_at_is_updated_at"] is True


@respx.mock
def test_office_location_used_when_location_is_null(
    http: HttpClient, example_company: Company
) -> None:
    mock_jobs(fixture("greenhouse_jobs.json"))
    posting = GreenhouseAdapter(http).fetch(example_company)[3]
    assert posting.location == "Austin, TX"


@respx.mock
def test_404_is_degraded_with_a_token_hint(http: HttpClient, example_company: Company) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded, match="token is probably wrong"):
        GreenhouseAdapter(http).fetch(example_company)


@respx.mock
def test_server_error_is_a_source_error(http: HttpClient, example_company: Company) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(500))
    with pytest.raises(SourceError):
        GreenhouseAdapter(http).fetch(example_company)


@respx.mock
def test_schema_drift_degrades_rather_than_crashes(
    http: HttpClient, example_company: Company
) -> None:
    mock_jobs(fixture("greenhouse_malformed.json"))
    with pytest.raises(SourceDegraded, match="did not match the expected schema"):
        GreenhouseAdapter(http).fetch(example_company)


@respx.mock
def test_unexpected_extra_fields_are_tolerated(
    http: HttpClient, example_company: Company
) -> None:
    """Greenhouse adds fields over time; that must not break a run."""
    payload = fixture("greenhouse_jobs.json")
    payload["jobs"][0]["brand_new_field"] = {"nested": True}
    payload["unexpected_top_level"] = 1
    mock_jobs(payload)
    assert len(GreenhouseAdapter(http).fetch(example_company)) == 5


@respx.mock
def test_empty_board_is_not_an_error(http: HttpClient, example_company: Company) -> None:
    mock_jobs({"jobs": [], "meta": {"total": 0}})
    assert GreenhouseAdapter(http).fetch(example_company) == []


def test_missing_token_is_rejected_before_any_request(http: HttpClient) -> None:
    company = Company(name="No Token Co", ats=ATS.GREENHOUSE, token=None)
    with pytest.raises(SourceError, match="no greenhouse token"):
        GreenhouseAdapter(http).fetch(company)


@respx.mock
def test_board_identity_returns_the_boards_own_name(
    http: HttpClient, example_company: Company
) -> None:
    respx.get(BOARD_URL).mock(
        return_value=httpx.Response(200, json=fixture("greenhouse_board.json"))
    )
    assert GreenhouseAdapter(http).board_identity(example_company) == "Example Corp"


@respx.mock
def test_board_identity_exposes_a_mismatched_token(
    http: HttpClient, example_company: Company
) -> None:
    respx.get(BOARD_URL).mock(
        return_value=httpx.Response(200, json=fixture("greenhouse_board_mismatch.json"))
    )
    identity = GreenhouseAdapter(http).board_identity(example_company)
    assert identity == "Completely Different Employer"
    assert identity != example_company.name


@respx.mock
def test_board_identity_degrades_on_404(http: HttpClient, example_company: Company) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded):
        GreenhouseAdapter(http).board_identity(example_company)
