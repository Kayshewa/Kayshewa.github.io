from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.config import Config
from jobhunt.db import open_db
from jobhunt.http import HttpClient
from jobhunt.models import ATS, Company
from jobhunt.pipeline import collect, run_stats
from jobhunt.db import utcnow

from .conftest import fixture

JOBS_URL = "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs"
OTHER_URL = "https://boards-api.greenhouse.io/v1/boards/othercorp/jobs"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


@pytest.fixture
def other_company() -> Company:
    return Company(name="Other Corp", ats=ATS.GREENHOUSE, token="othercorp", token_verified=True)


@respx.mock
def test_collect_normalizes_and_dedupes(
    config: Config, http: HttpClient, example_company: Company
) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))

    result = collect(config, http, companies=[example_company])

    # Five jobs in, four out: two entries are the same requisition cross-posted.
    assert len(result.postings) == 4
    assert result.sources_ok == 1
    assert result.sources_failed == 0


@respx.mock
def test_collect_persists_and_reports_new(
    config: Config, http: HttpClient, example_company: Company, tmp_path: Path
) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))

    with open_db(tmp_path / "jobhunt.db") as db:
        first = collect(config, http, db=db, companies=[example_company])
        assert len(first.new_ids) == 4
        assert db.stats()["postings_total"] == 4

        second = collect(config, http, db=db, companies=[example_company])
        assert second.new_ids == set()          # idempotent: two runs, no double-surface
        assert db.stats()["postings_total"] == 4


@respx.mock
def test_one_bad_source_does_not_abort_the_run(
    config: Config, http: HttpClient, example_company: Company, other_company: Company
) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    respx.get(OTHER_URL).mock(return_value=httpx.Response(404))

    result = collect(config, http, companies=[example_company, other_company])

    assert len(result.postings) == 4
    assert result.sources_ok == 1
    assert result.sources_failed == 1
    assert any("404" in error for error in result.errors)
    degraded = [h for h in result.health if h.degraded]
    assert len(degraded) == 1
    assert degraded[0].company == "Other Corp"


@respx.mock
def test_failures_are_reported_not_swallowed(
    config: Config, http: HttpClient, other_company: Company
) -> None:
    respx.get(OTHER_URL).mock(return_value=httpx.Response(500))
    result = collect(config, http, companies=[other_company])
    assert result.sources_ok == 0
    assert result.errors, "a dead source must produce a warning, never silence"


def test_disabled_and_unresolved_companies_are_skipped_with_reasons(
    config: Config, http: HttpClient
) -> None:
    disabled = Company(name="Off Co", ats=ATS.GREENHOUSE, token="offco", enabled=False)
    unresolved = Company(name="Unknown ATS Co", ats=ATS.UNKNOWN, token=None)
    tokenless = Company(name="Tokenless Co", ats=ATS.LEVER, token=None)

    result = collect(config, http, companies=[disabled, unresolved, tokenless])

    assert result.postings == []
    assert any("Off Co (disabled)" in s for s in result.skipped)
    assert any("Unknown ATS Co" in s for s in result.skipped)
    assert any("Tokenless Co" in s and "no ATS resolved" in s for s in result.skipped)


def test_every_ats_except_unknown_has_an_adapter(config: Config) -> None:
    """A registry entry pointing at an ATS with no adapter would be silently skipped."""
    from jobhunt.sources import adapter_for

    for ats in ATS:
        if ats is ATS.UNKNOWN:
            assert adapter_for(ats) is None
        else:
            assert adapter_for(ats) is not None, f"no adapter for {ats.value}"


@respx.mock
def test_unverified_token_flags_every_posting(
    config: Config, http: HttpClient, unverified_company: Company
) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    result = collect(config, http, companies=[unverified_company])
    assert result.postings
    assert all("unverified_source" in p.flags for p in result.postings)


@respx.mock
def test_run_stats_summarize_the_run(
    config: Config, http: HttpClient, example_company: Company, other_company: Company
) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    respx.get(OTHER_URL).mock(return_value=httpx.Response(404))

    started = utcnow()
    result = collect(config, http, companies=[example_company, other_company])
    stats = run_stats(result, started)

    assert stats.started_at == started
    assert stats.finished_at is not None
    assert stats.postings_seen == 4
    assert stats.sources_ok == 1
    assert stats.sources_failed == 1
    assert stats.errors
