from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.config import Config
from jobhunt.db import open_db
from jobhunt.http import HttpClient
from jobhunt.models import ATS, Company, SourceHealth
from jobhunt.pipeline import collect, detect_coverage_regressions, run_stats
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


# ---- coverage regressions -------------------------------------------------


def _health(company: str, postings: int, *, ok: bool = True) -> SourceHealth:
    return SourceHealth(source="greenhouse", company=company, ok=ok, postings=postings)


def test_a_source_that_goes_quiet_is_flagged(tmp_path: Path) -> None:
    """200 OK with zero jobs, after a history of jobs, is the silent-failure case."""
    with open_db(tmp_path / "j.db") as db:
        for count in (12, 11, 13):
            run_id = db.start_run()
            db.record_health(run_id, [_health("Example Corp", count)])

        health = [_health("Example Corp", 0)]
        warnings = detect_coverage_regressions(db, health)

    assert len(warnings) == 1
    assert "Example Corp" in warnings[0]
    assert health[0].degraded is True
    assert health[0].error is not None and "up to 13" in health[0].error
    # Still a successful fetch — this is a warning, not a failed source.
    assert health[0].ok is True


def test_a_source_with_no_history_is_not_flagged(tmp_path: Path) -> None:
    """First run against a board says nothing; an empty board is a normal starting state."""
    with open_db(tmp_path / "j.db") as db:
        assert detect_coverage_regressions(db, [_health("Example Corp", 0)]) == []


def test_a_source_that_was_always_empty_is_not_flagged(tmp_path: Path) -> None:
    with open_db(tmp_path / "j.db") as db:
        for _ in range(3):
            run_id = db.start_run()
            db.record_health(run_id, [_health("Example Corp", 0)])
        assert detect_coverage_regressions(db, [_health("Example Corp", 0)]) == []


def test_failed_fetches_do_not_establish_a_baseline(tmp_path: Path) -> None:
    """A run where the board errored says nothing about whether it has jobs."""
    with open_db(tmp_path / "j.db") as db:
        run_id = db.start_run()
        db.record_health(run_id, [_health("Example Corp", 9, ok=False)])
        assert detect_coverage_regressions(db, [_health("Example Corp", 0)]) == []


def test_a_source_still_returning_jobs_is_not_flagged(tmp_path: Path) -> None:
    with open_db(tmp_path / "j.db") as db:
        run_id = db.start_run()
        db.record_health(run_id, [_health("Example Corp", 12)])
        assert detect_coverage_regressions(db, [_health("Example Corp", 12)]) == []


def test_history_only_reaches_back_the_lookback_window(tmp_path: Path) -> None:
    """A board empty for a while stops being news — otherwise the warning never clears."""
    with open_db(tmp_path / "j.db") as db:
        run_id = db.start_run()
        db.record_health(run_id, [_health("Example Corp", 20)])
        for _ in range(3):
            run_id = db.start_run()
            db.record_health(run_id, [_health("Example Corp", 0)])

        assert detect_coverage_regressions(db, [_health("Example Corp", 0)], lookback=2) == []
        assert detect_coverage_regressions(db, [_health("Example Corp", 0)], lookback=5) != []
