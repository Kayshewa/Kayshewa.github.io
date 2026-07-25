from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest
import respx
from click.testing import CliRunner, Result

from jobhunt.cli import main

from .conftest import PROJECT_CONFIG_DIR, fixture

JOBS_URL = "https://boards-api.greenhouse.io/v1/boards/cognite/jobs"
BOARD_URL = "https://boards-api.greenhouse.io/v1/boards/cognite"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[Path, Path]:
    """A writable copy of the real config, so tests can mutate companies.yaml."""
    config_dir = tmp_path / "config"
    shutil.copytree(PROJECT_CONFIG_DIR, config_dir)
    return config_dir, tmp_path / "data"


def invoke(sandbox: tuple[Path, Path], *args: str) -> Result:
    config_dir, data_dir = sandbox
    return CliRunner().invoke(
        main, ["--config-dir", str(config_dir), "--data-dir", str(data_dir), *args]
    )


def test_companies_list(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "companies", "list", "--enabled-only")
    assert result.exit_code == 0
    assert "Cognite" in result.output
    assert "unverified" in result.output


def test_companies_add_then_disable(sandbox: tuple[Path, Path]) -> None:
    added = invoke(sandbox, "companies", "add", "Test Co", "--ats", "lever", "--token", "testco")
    assert added.exit_code == 0
    assert "unverified" in added.output

    listed = invoke(sandbox, "companies", "list")
    assert "Test Co" in listed.output

    disabled = invoke(sandbox, "companies", "disable", "Test Co")
    assert disabled.exit_code == 0

    after = invoke(sandbox, "companies", "list", "--enabled-only")
    assert "Test Co" not in after.output


def test_companies_add_rejects_duplicates(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "companies", "add", "Cognite", "--ats", "greenhouse")
    assert result.exit_code != 0
    assert "already in the registry" in result.output


def test_unknown_company_is_an_error(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "run", "--company", "Nonexistent Co")
    assert result.exit_code != 0
    assert "unknown company" in result.output


@respx.mock
def test_run_dry_run_writes_nothing(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))

    result = invoke(sandbox, "run", "--dry-run", "--company", "Cognite", "--no-cache")
    assert result.exit_code == 0
    assert "dry run" in result.output
    assert "Principal Value Engineer" in result.output

    _, data_dir = sandbox
    assert not (data_dir / "jobhunt.db").exists()


@respx.mock
def test_run_stores_and_warns_about_unverified_tokens(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))

    result = invoke(sandbox, "run", "--company", "Cognite", "--no-cache")
    assert result.exit_code == 0
    assert "unverified ATS tokens" in result.output

    stats = invoke(sandbox, "db", "stats")
    assert "postings_total       4" in stats.output

    postings = invoke(sandbox, "db", "postings")
    assert "[unverified source]" in postings.output


@respx.mock
def test_run_exits_nonzero_when_a_source_fails(sandbox: tuple[Path, Path]) -> None:
    """A dead source must never look like a clean run to cron."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(404))
    result = invoke(sandbox, "run", "--company", "Cognite", "--no-cache")
    assert result.exit_code == 1
    assert "Source health" in result.output


@respx.mock
def test_sources_check_accepts_a_matching_board(sandbox: tuple[Path, Path]) -> None:
    respx.get(BOARD_URL).mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "Cognite"})
    )
    for token in ("samsara", "datarobot", "databricks"):
        respx.get(f"https://boards-api.greenhouse.io/v1/boards/{token}").mock(
            return_value=httpx.Response(200, json={"id": 2, "name": token.title()})
        )

    result = invoke(sandbox, "sources", "check", "--record", "--no-cache")
    assert result.exit_code == 0
    assert "all sources healthy" in result.output

    verified = invoke(sandbox, "companies", "list", "--enabled-only")
    assert "NO" not in verified.output


@respx.mock
def test_sources_check_catches_a_token_pointing_elsewhere(sandbox: tuple[Path, Path]) -> None:
    """The poisoning case: a valid board that belongs to somebody else."""
    respx.get(BOARD_URL).mock(
        return_value=httpx.Response(200, json=fixture("greenhouse_board_mismatch.json"))
    )
    for token in ("samsara", "datarobot", "databricks"):
        respx.get(f"https://boards-api.greenhouse.io/v1/boards/{token}").mock(
            return_value=httpx.Response(200, json={"id": 2, "name": token.title()})
        )

    result = invoke(sandbox, "sources", "check", "--record", "--no-cache")
    assert result.exit_code == 1
    assert "TOKEN POINTS ELSEWHERE" in result.output

    # Cognite must remain unverified even though the other three passed.
    listed = invoke(sandbox, "companies", "list", "--enabled-only")
    cognite_line = next(
        line for line in listed.output.splitlines() if line.startswith("Cognite")
    )
    assert "NO" in cognite_line


@respx.mock
def test_dismiss_marks_a_posting(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    invoke(sandbox, "run", "--company", "Cognite", "--no-cache")

    listed = invoke(sandbox, "db", "postings", "--limit", "1")
    posting_id = listed.output.split()[0]

    result = invoke(sandbox, "dismiss", posting_id)
    assert result.exit_code == 0

    stats = invoke(sandbox, "db", "stats")
    assert "postings_dismissed   1" in stats.output


def test_dismiss_unknown_id(sandbox: tuple[Path, Path]) -> None:
    invoke(sandbox, "db", "init")
    result = invoke(sandbox, "dismiss", "deadbeef")
    assert result.exit_code != 0
    assert "no posting with id" in result.output


def test_db_init_reports_schema_version(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "db", "init")
    assert result.exit_code == 0
    assert "schema v1" in result.output


def test_bad_config_dir_is_a_clean_error(tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["--config-dir", str(tmp_path / "nope"), "companies", "list"])
    assert result.exit_code != 0
    assert "config directory not found" in result.output
