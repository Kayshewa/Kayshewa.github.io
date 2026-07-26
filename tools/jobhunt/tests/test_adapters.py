"""Tests for the Tier 1 and Tier 2 adapters added in Phase 3.

Greenhouse has its own module (test_greenhouse.py); this covers the other five.
No network: every response is served from a fixture through respx.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
import respx

from jobhunt.http import HttpClient
from jobhunt.models import ATS, Company, CompSource
from jobhunt.sources.ashby import AshbyAdapter
from jobhunt.sources.base import SourceDegraded, SourceError
from jobhunt.sources.lever import LeverAdapter
from jobhunt.sources.smartrecruiters import SmartRecruitersAdapter
from jobhunt.sources.workable import WorkableAdapter
from jobhunt.sources.workday import WorkdayAdapter, parse_relative_date, parse_token

from .conftest import fixture

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


def company(ats: ATS, token: str) -> Company:
    return Company(name="Example Corp", ats=ats, token=token, token_verified=True)


# =========================================================================
# Lever
# =========================================================================

LEVER_URL = "https://api.lever.co/v0/postings/examplecorp"


@respx.mock
def test_lever_fetches_and_maps(http: HttpClient) -> None:
    respx.get(LEVER_URL).mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    postings = LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))

    assert len(postings) == 3
    first = postings[0]
    assert first.title == "Principal Value Engineer, Energy"
    assert first.location == "Houston, TX"
    assert first.url.endswith("aaaaaaaaaaaa")
    assert first.departments == ["Value Engineering"]
    assert first.description_text is not None
    assert "Travel up to 25%" in first.description_text


@respx.mock
def test_lever_epoch_milliseconds_are_not_seconds(http: HttpClient) -> None:
    """Off by 1000 is the difference between 2026 and 1970."""
    respx.get(LEVER_URL).mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    posting = LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))[0]
    assert posting.posted_at is not None
    assert posting.posted_at.year == 2026


@respx.mock
def test_lever_merges_workplace_type_into_location(http: HttpClient) -> None:
    respx.get(LEVER_URL).mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    remote = LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))[1]
    assert remote.location == "Remote - San Francisco, CA"


@respx.mock
def test_lever_reads_annual_salary_only(http: HttpClient) -> None:
    respx.get(LEVER_URL).mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    postings = LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))
    assert postings[0].comp is not None
    assert postings[0].comp.low == 210000
    assert postings[0].comp.source is CompSource.PUBLISHED
    # per-hour-wage must not become a salary
    assert postings[2].comp is None


@respx.mock
def test_lever_array_response_shape_is_enforced(http: HttpClient) -> None:
    respx.get(LEVER_URL).mock(return_value=httpx.Response(200, json={"postings": []}))
    with pytest.raises(SourceDegraded, match="expected a JSON array"):
        LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))


@respx.mock
def test_lever_404_degrades(http: HttpClient) -> None:
    respx.get(LEVER_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded, match="token is probably wrong"):
        LeverAdapter(http).fetch(company(ATS.LEVER, "examplecorp"))


def test_lever_has_no_verifiable_identity(http: HttpClient) -> None:
    assert LeverAdapter(http).board_identity(company(ATS.LEVER, "examplecorp")) is None


# =========================================================================
# Ashby
# =========================================================================

ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/examplecorp"


@respx.mock
def test_ashby_fetches_listed_jobs_only(http: HttpClient) -> None:
    """An unlisted posting isn't public — surfacing it would be a false positive."""
    respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    postings = AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))
    assert len(postings) == 2
    assert all("Confidential" not in p.title for p in postings)


@respx.mock
def test_ashby_requests_compensation(http: HttpClient) -> None:
    route = respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))
    assert route.calls[0].request.url.params["includeCompensation"] == "true"


@respx.mock
def test_ashby_parses_rendered_compensation_string(http: HttpClient) -> None:
    respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    posting = AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))[0]
    assert posting.comp is not None
    assert posting.comp.low == 215000
    assert posting.comp.high == 265000


@respx.mock
def test_ashby_respects_the_employers_choice_to_hide_comp(http: HttpClient) -> None:
    """shouldDisplayCompensationOnJobBoard: false means don't read it at all."""
    respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    hidden = AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))[1]
    assert hidden.comp is None


@respx.mock
def test_ashby_remote_flag_joins_the_location(http: HttpClient) -> None:
    respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    remote = AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))[1]
    assert remote.location == "Remote - New York, NY"


@respx.mock
def test_ashby_missing_published_at_falls_back_and_flags(http: HttpClient) -> None:
    respx.get(ASHBY_URL).mock(
        return_value=httpx.Response(200, json=fixture("ashby_board.json"))
    )
    posting = AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))[1]
    assert posting.raw["posted_at_is_updated_at"] is True


@respx.mock
def test_ashby_404_degrades(http: HttpClient) -> None:
    respx.get(ASHBY_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded, match="token is probably wrong"):
        AshbyAdapter(http).fetch(company(ATS.ASHBY, "examplecorp"))


# =========================================================================
# Workable
# =========================================================================

WORKABLE_URL = "https://apply.workable.com/api/v1/widget/accounts/examplecorp"


@respx.mock
def test_workable_fetches_with_details(http: HttpClient) -> None:
    route = respx.get(WORKABLE_URL).mock(
        return_value=httpx.Response(200, json=fixture("workable_account.json"))
    )
    postings = WorkableAdapter(http).fetch(company(ATS.WORKABLE, "examplecorp"))
    assert route.calls[0].request.url.params["details"] == "true"
    assert len(postings) == 2


@respx.mock
def test_workable_assembles_description_sections(http: HttpClient) -> None:
    respx.get(WORKABLE_URL).mock(
        return_value=httpx.Response(200, json=fixture("workable_account.json"))
    )
    posting = WorkableAdapter(http).fetch(company(ATS.WORKABLE, "examplecorp"))[0]
    assert posting.description_html is not None
    assert "transformer" in posting.description_html
    assert "8+ years" in posting.description_html


@respx.mock
def test_workable_builds_a_readable_location(http: HttpClient) -> None:
    respx.get(WORKABLE_URL).mock(
        return_value=httpx.Response(200, json=fixture("workable_account.json"))
    )
    postings = WorkableAdapter(http).fetch(company(ATS.WORKABLE, "examplecorp"))
    assert postings[0].location == "Houston, Texas"
    assert postings[1].location is not None
    assert "Germany" in postings[1].location   # non-US stays visible for the filter


@respx.mock
def test_workable_identity_is_verifiable(http: HttpClient) -> None:
    respx.get(WORKABLE_URL).mock(
        return_value=httpx.Response(200, json=fixture("workable_account.json"))
    )
    assert WorkableAdapter(http).board_identity(company(ATS.WORKABLE, "examplecorp")) == (
        "Example Corp"
    )


@respx.mock
def test_workable_403_degrades(http: HttpClient) -> None:
    respx.get(WORKABLE_URL).mock(return_value=httpx.Response(403))
    with pytest.raises(SourceDegraded, match="token is probably wrong"):
        WorkableAdapter(http).fetch(company(ATS.WORKABLE, "examplecorp"))


# =========================================================================
# SmartRecruiters
# =========================================================================

SR_LIST = "https://api.smartrecruiters.com/v1/companies/examplecorp/postings"
SR_DETAIL = "https://api.smartrecruiters.com/v1/companies/examplecorp/postings/743999900000001"


def mock_smartrecruiters() -> None:
    respx.get(SR_LIST).mock(
        return_value=httpx.Response(200, json=fixture("smartrecruiters_postings.json"))
    )
    respx.get(SR_DETAIL).mock(
        return_value=httpx.Response(200, json=fixture("smartrecruiters_detail.json"))
    )
    respx.get(
        "https://api.smartrecruiters.com/v1/companies/examplecorp/postings/743999900000002"
    ).mock(return_value=httpx.Response(404))


@respx.mock
def test_smartrecruiters_fetches_and_maps(http: HttpClient) -> None:
    mock_smartrecruiters()
    postings = SmartRecruitersAdapter(http).fetch(company(ATS.SMARTRECRUITERS, "examplecorp"))
    assert len(postings) == 2
    assert postings[0].title == "Value Consultant, Industrial Gas"
    assert postings[0].location == "Houston, TX"


@respx.mock
def test_smartrecruiters_pulls_the_description_from_the_detail_endpoint(
    http: HttpClient,
) -> None:
    mock_smartrecruiters()
    posting = SmartRecruitersAdapter(http).fetch(company(ATS.SMARTRECRUITERS, "examplecorp"))[0]
    assert posting.description_html is not None
    assert "cryogenic" in posting.description_html


@respx.mock
def test_smartrecruiters_missing_detail_degrades_that_posting_only(http: HttpClient) -> None:
    mock_smartrecruiters()
    postings = SmartRecruitersAdapter(http).fetch(company(ATS.SMARTRECRUITERS, "examplecorp"))
    assert postings[1].description_html is None   # detail 404'd
    assert postings[1].title == "Junior Support Analyst"


@respx.mock
def test_smartrecruiters_detail_cap_is_marked_not_silent(http: HttpClient) -> None:
    """Past the cap, a posting has no body — scoring must know that's missing data."""
    mock_smartrecruiters()
    postings = SmartRecruitersAdapter(http, max_details=1).fetch(
        company(ATS.SMARTRECRUITERS, "examplecorp")
    )
    assert postings[0].raw.get("description_not_fetched") is None
    assert postings[1].raw["description_not_fetched"] is True


@respx.mock
def test_smartrecruiters_identity_is_verifiable(http: HttpClient) -> None:
    mock_smartrecruiters()
    identity = SmartRecruitersAdapter(http).board_identity(
        company(ATS.SMARTRECRUITERS, "examplecorp")
    )
    assert identity == "Example Corp"


@respx.mock
def test_smartrecruiters_404_degrades(http: HttpClient) -> None:
    respx.get(SR_LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded, match="token is probably wrong"):
        SmartRecruitersAdapter(http).fetch(company(ATS.SMARTRECRUITERS, "examplecorp"))


# =========================================================================
# Workday
# =========================================================================

WD_JOBS = "https://examplecorp.wd5.myworkdayjobs.com/wday/cxs/examplecorp/External_Careers/jobs"
WD_DETAIL = (
    "https://examplecorp.wd5.myworkdayjobs.com/wday/cxs/examplecorp/External_Careers"
    "/job/Houston-Texas/Principal-Industry-Solutions-Leader_R-98765"
)


@pytest.mark.parametrize(
    ("token", "tenant", "dc", "site"),
    [
        ("examplecorp:wd5:External_Careers", "examplecorp", "5", "External_Careers"),
        ("acme-corp:wd103:Careers", "acme-corp", "103", "Careers"),
    ],
)
def test_workday_token_parsing(token: str, tenant: str, dc: str, site: str) -> None:
    target = parse_token(token, "Example Corp")
    assert target.tenant == tenant
    assert target.data_center == dc
    assert target.site == site
    assert target.host == f"https://{tenant}.wd{dc}.myworkdayjobs.com"


@pytest.mark.parametrize("token", ["examplecorp", "examplecorp:External_Careers", "a:b:c", ""])
def test_workday_malformed_token_is_a_loud_config_error(token: str) -> None:
    with pytest.raises(SourceError, match="workday token|no workday token"):
        parse_token(token, "Example Corp")


@pytest.mark.parametrize(
    ("text", "days_ago"),
    [
        ("Posted Today", 0),
        ("Posted Yesterday", 1),
        ("Posted 6 Days Ago", 6),
        ("Posted 30+ Days Ago", 30),
        ("Posted 2 Months Ago", 60),
    ],
)
def test_workday_relative_dates(text: str, days_ago: int) -> None:
    parsed = parse_relative_date(text, now=NOW)
    assert parsed is not None
    assert (NOW - parsed).days == days_ago


def test_workday_unparseable_relative_date_returns_none() -> None:
    assert parse_relative_date("Recently posted", now=NOW) is None
    assert parse_relative_date(None, now=NOW) is None


@respx.mock
def test_workday_fetches_and_maps(http: HttpClient) -> None:
    respx.post(WD_JOBS).mock(return_value=httpx.Response(200, json=fixture("workday_jobs.json")))
    respx.get(WD_DETAIL).mock(
        return_value=httpx.Response(200, json=fixture("workday_detail.json"))
    )
    respx.route(method="GET", url__startswith="https://examplecorp.wd5").mock(
        return_value=httpx.Response(404)
    )

    postings = WorkdayAdapter(http).fetch(company(ATS.WORKDAY, "examplecorp:wd5:External_Careers"))
    assert len(postings) == 2
    assert postings[0].title.startswith("Principal Industry Solutions Leader")
    assert postings[0].location == "Houston, Texas"


@respx.mock
def test_workday_detail_supplies_a_real_date_and_body(http: HttpClient) -> None:
    respx.post(WD_JOBS).mock(return_value=httpx.Response(200, json=fixture("workday_jobs.json")))
    respx.get(WD_DETAIL).mock(
        return_value=httpx.Response(200, json=fixture("workday_detail.json"))
    )
    respx.route(method="GET", url__startswith="https://examplecorp.wd5").mock(
        return_value=httpx.Response(404)
    )

    posting = WorkdayAdapter(http).fetch(
        company(ATS.WORKDAY, "examplecorp:wd5:External_Careers")
    )[0]
    assert posting.posted_at is not None
    assert posting.posted_at.date().isoformat() == "2026-07-19"
    assert "posted_at_is_updated_at" not in posting.raw   # a real startDate, not a bucket
    assert posting.description_html is not None
    assert "Gulf Coast" in posting.description_html


@respx.mock
def test_workday_relative_date_is_flagged_as_approximate(http: HttpClient) -> None:
    """'Posted 30+ Days Ago' is a bucket; it must never look like a posting date."""
    respx.post(WD_JOBS).mock(return_value=httpx.Response(200, json=fixture("workday_jobs.json")))
    respx.route(method="GET", url__startswith="https://examplecorp.wd5").mock(
        return_value=httpx.Response(404)
    )

    postings = WorkdayAdapter(http).fetch(company(ATS.WORKDAY, "examplecorp:wd5:External_Careers"))
    second = postings[1]
    assert second.raw["posted_at_is_updated_at"] is True
    assert second.raw["posted_on_text"] == "Posted 30+ Days Ago"


@respx.mock
def test_workday_builds_urls_for_both_path_shapes(http: HttpClient) -> None:
    respx.post(WD_JOBS).mock(return_value=httpx.Response(200, json=fixture("workday_jobs.json")))
    respx.route(method="GET", url__startswith="https://examplecorp.wd5").mock(
        return_value=httpx.Response(404)
    )

    postings = WorkdayAdapter(http, max_details=0).fetch(
        company(ATS.WORKDAY, "examplecorp:wd5:External_Careers")
    )
    # bare /job/... gets locale and site prepended
    assert postings[0].url == (
        "https://examplecorp.wd5.myworkdayjobs.com/en-US/External_Careers"
        "/job/Houston-Texas/Principal-Industry-Solutions-Leader_R-98765"
    )
    # already-scoped path is used as-is
    assert postings[1].url == (
        "https://examplecorp.wd5.myworkdayjobs.com/en-US/External_Careers"
        "/job/Bengaluru/Associate-Buyer_R-98766"
    )


@respx.mock
def test_workday_404_means_wrong_tenant_or_site(http: HttpClient) -> None:
    respx.post(WD_JOBS).mock(return_value=httpx.Response(404))
    with pytest.raises(SourceDegraded, match="tenant or site is probably wrong"):
        WorkdayAdapter(http).fetch(company(ATS.WORKDAY, "examplecorp:wd5:External_Careers"))


@respx.mock
def test_workday_skips_details_when_capped(http: HttpClient) -> None:
    respx.post(WD_JOBS).mock(return_value=httpx.Response(200, json=fixture("workday_jobs.json")))
    postings = WorkdayAdapter(http, max_details=0).fetch(
        company(ATS.WORKDAY, "examplecorp:wd5:External_Careers")
    )
    assert all(p.raw["description_not_fetched"] is True for p in postings)
