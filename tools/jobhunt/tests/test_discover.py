from __future__ import annotations

import httpx
import pytest
import respx

from jobhunt.discover import (
    Evidence,
    discover,
    names_match,
    slug_candidates,
    sniff_careers_page,
)
from jobhunt.http import HttpClient
from jobhunt.models import ATS

from .conftest import fixture


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


@pytest.fixture
def http(tmp_path: object) -> HttpClient:
    return HttpClient(cache_dir=None, use_cache=False)


# ---- slug candidates -------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Cognite", ["cognite"]),
        ("Baker Hughes", ["bakerhughes", "baker-hughes", "baker"]),
        ("Hitachi Energy", ["hitachienergy", "hitachi-energy", "hitachi"]),
        ("GE Vernova", ["gevernova", "ge-vernova", "ge"]),
        ("Acme Technologies Inc", ["acmetechnologiesinc", "acme-technologies-inc", "acme"]),
    ],
)
def test_slug_candidates(name: str, expected: list[str]) -> None:
    candidates = slug_candidates(name)
    for want in expected:
        assert want in candidates, f"{want!r} missing from {candidates}"


def test_slug_candidates_drops_corporate_suffixes() -> None:
    candidates = slug_candidates("Acme Energy Solutions LLC")
    assert "acme" in candidates


def test_slug_candidates_are_bounded() -> None:
    """Every candidate is a live request against somebody's API."""
    assert len(slug_candidates("A B C D E F G H", limit=4)) <= 4


def test_slug_candidates_of_an_unusable_name() -> None:
    assert slug_candidates("!!!") == []


# ---- careers-page sniffing -------------------------------------------------


def test_sniff_greenhouse_embed() -> None:
    page = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=cognite"></script>'
    assert sniff_careers_page(page) == [(ATS.GREENHOUSE, "cognite")]


def test_sniff_greenhouse_new_host() -> None:
    page = '<a href="https://job-boards.greenhouse.io/examplecorp/jobs/41">Careers</a>'
    assert sniff_careers_page(page) == [(ATS.GREENHOUSE, "examplecorp")]


def test_sniff_lever() -> None:
    page = '<a href="https://jobs.lever.co/leverdemo/">See openings</a>'
    assert sniff_careers_page(page) == [(ATS.LEVER, "leverdemo")]


def test_sniff_ashby() -> None:
    page = '<iframe src="https://jobs.ashbyhq.com/example.co"></iframe>'
    assert sniff_careers_page(page) == [(ATS.ASHBY, "example.co")]


def test_sniff_workable() -> None:
    page = '<a href="https://apply.workable.com/exampleco/">Jobs</a>'
    assert sniff_careers_page(page) == [(ATS.WORKABLE, "exampleco")]


def test_sniff_smartrecruiters() -> None:
    page = '<a href="https://careers.smartrecruiters.com/ExampleCo">Careers</a>'
    assert sniff_careers_page(page) == [(ATS.SMARTRECRUITERS, "ExampleCo")]


def test_sniff_workday_builds_the_composite_token() -> None:
    """Workday's token is tenant:wdN:site — all three live in the URL, none guessable."""
    page = '<a href="https://acme.wd5.myworkdayjobs.com/en-US/acme_careers">Search jobs</a>'
    assert sniff_careers_page(page) == [(ATS.WORKDAY, "acme:wd5:acme_careers")]


def test_sniff_workday_without_a_locale_segment() -> None:
    page = '<a href="https://acme.wd1.myworkdayjobs.com/External">Search</a>'
    assert sniff_careers_page(page) == [(ATS.WORKDAY, "acme:wd1:External")]


def test_sniff_ignores_non_token_path_segments() -> None:
    """`embed` and `api` sit where a token does, and are not anyone's board."""
    page = '<script src="https://boards.greenhouse.io/embed/job_board/js"></script>'
    assert sniff_careers_page(page) == []


def test_sniff_finds_several_and_deduplicates() -> None:
    page = (
        '<a href="https://jobs.lever.co/exampleco">A</a>'
        '<a href="https://jobs.lever.co/exampleco">B</a>'
        '<a href="https://boards.greenhouse.io/otherco">C</a>'
    )
    assert sniff_careers_page(page) == [
        (ATS.GREENHOUSE, "otherco"),
        (ATS.LEVER, "exampleco"),
    ]


def test_sniff_a_page_with_no_ats() -> None:
    assert sniff_careers_page("<html><body>Email us at jobs@example.com</body></html>") == []


def test_sniff_does_not_match_a_bare_company_slug() -> None:
    """A confident-looking token pulled from unrelated markup is the failure to avoid."""
    page = '<div class="cognite">We use Greenhouse for applications.</div>'
    assert sniff_careers_page(page) == []


# ---- name matching ---------------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "reported", "expected"),
    [
        ("Cognite", "Cognite", True),
        ("Cognite", "Cognite AS", True),
        ("Baker Hughes", "Baker Hughes Company", True),
        ("GE Vernova", "GE Vernova Energy", True),
        ("Delta", "Delta Air Lines", False),
        ("Cognite", "Delta Air Lines", False),
        ("Cognite", "", False),
    ],
)
def test_names_match(configured: str, reported: str, expected: bool) -> None:
    assert names_match(configured, reported) is expected


# ---- discovery -------------------------------------------------------------


@respx.mock
def test_careers_page_short_circuits_probing(http: HttpClient) -> None:
    """An employer-published link makes guessing unnecessary — and the probes stop."""
    respx.get("https://example.com/careers").mock(
        return_value=httpx.Response(
            200, html='<a href="https://boards.greenhouse.io/examplecorp">Jobs</a>'
        )
    )

    result = discover(http, "Example Corp", careers_url="https://example.com/careers")

    assert len(result.proposals) == 1
    proposal = result.proposals[0]
    assert proposal.ats is ATS.GREENHOUSE
    assert proposal.token == "examplecorp"
    assert proposal.evidence is Evidence.CAREERS_PAGE
    assert result.tried == 1  # no slug probing happened at all


@respx.mock
def test_an_unreadable_careers_page_falls_back_to_probing(http: HttpClient) -> None:
    respx.get("https://example.com/careers").mock(return_value=httpx.Response(404))
    respx.route(method="GET", url__startswith="https://boards-api.greenhouse.io").mock(
        return_value=httpx.Response(404)
    )
    respx.route(method="GET", host="api.lever.co").mock(return_value=httpx.Response(404))
    respx.route(method="GET", host="api.ashbyhq.com").mock(return_value=httpx.Response(404))
    respx.route(method="GET", host="api.smartrecruiters.com").mock(
        return_value=httpx.Response(404)
    )
    respx.route(method="GET", host="apply.workable.com").mock(return_value=httpx.Response(404))

    result = discover(http, "Example Corp", careers_url="https://example.com/careers")

    assert result.errors and "careers page unreadable" in result.errors[0]
    assert result.tried > 1
    assert result.proposals == []


@respx.mock
def test_a_named_board_that_matches_is_proposed(http: HttpClient) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/examplecorp").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "Example Corp"})
    )
    respx.route(host="boards-api.greenhouse.io").mock(return_value=httpx.Response(404))

    result = discover(http, "Example Corp", ats_filter=[ATS.GREENHOUSE])

    assert len(result.proposals) == 1
    assert result.proposals[0].evidence is Evidence.NAME_MATCH
    assert result.proposals[0].board_name == "Example Corp"
    assert result.rejected == []


@respx.mock
def test_a_board_belonging_to_someone_else_is_rejected_not_proposed(http: HttpClient) -> None:
    """The poisoning case: the slug resolves, but to a different employer's jobs."""
    respx.get("https://boards-api.greenhouse.io/v1/boards/delta").mock(
        return_value=httpx.Response(200, json={"id": 9, "name": "Delta Air Lines"})
    )
    respx.route(host="boards-api.greenhouse.io").mock(return_value=httpx.Response(404))

    result = discover(http, "Delta", ats_filter=[ATS.GREENHOUSE])

    assert result.proposals == []
    assert len(result.rejected) == 1
    assert result.rejected[0].evidence is Evidence.NAME_MISMATCH
    assert result.rejected[0].board_name == "Delta Air Lines"


@respx.mock
def test_an_anonymous_board_is_proposed_with_a_caveat(http: HttpClient) -> None:
    """Lever publishes no employer name, so existence is all the evidence there is."""
    respx.route(method="GET", url__startswith="https://api.lever.co/v0/postings/exampleco").mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    respx.route(method="GET", host="api.lever.co").mock(return_value=httpx.Response(404))

    result = discover(http, "ExampleCo", ats_filter=[ATS.LEVER])

    assert len(result.proposals) == 1
    proposal = result.proposals[0]
    assert proposal.evidence is Evidence.BOARD_HAS_JOBS
    assert proposal.postings and proposal.postings > 0
    assert "confirm by hand" in proposal.detail


@respx.mock
def test_proposals_are_ordered_by_strength_of_evidence(http: HttpClient) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/exampleco").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "ExampleCo"})
    )
    respx.route(method="GET", url__startswith="https://api.lever.co/v0/postings/exampleco").mock(
        return_value=httpx.Response(200, json=fixture("lever_postings.json"))
    )
    respx.route(method="GET", host="api.lever.co").mock(return_value=httpx.Response(404))
    respx.route(method="GET", host="boards-api.greenhouse.io").mock(
        return_value=httpx.Response(404)
    )

    result = discover(http, "ExampleCo", ats_filter=[ATS.LEVER, ATS.GREENHOUSE])

    assert [p.evidence for p in result.proposals] == [
        Evidence.NAME_MATCH,
        Evidence.BOARD_HAS_JOBS,
    ]
    assert result.best is not None and result.best.ats is ATS.GREENHOUSE


@respx.mock
def test_workday_is_never_probed(http: HttpClient) -> None:
    """There is no slug to guess — tenant, data centre, and site all have to be known."""
    respx.route(host="boards-api.greenhouse.io").mock(return_value=httpx.Response(404))

    result = discover(http, "Example Corp", ats_filter=[ATS.WORKDAY, ATS.GREENHOUSE])

    assert all("myworkdayjobs" not in str(call.request.url) for call in respx.calls)
    assert respx.calls  # it did probe Greenhouse, so the filter isn't just empty
    assert result.proposals == []


@respx.mock
def test_proposal_command_is_runnable(http: HttpClient) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/examplecorp").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "Example Corp"})
    )
    respx.route(host="boards-api.greenhouse.io").mock(return_value=httpx.Response(404))
    result = discover(http, "Example Corp", ats_filter=[ATS.GREENHOUSE])
    assert result.proposals[0].as_command() == (
        'jobhunt companies add "Example Corp" --ats greenhouse --token examplecorp'
    )
