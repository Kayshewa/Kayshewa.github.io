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


def mock_links_live(status: int = 200) -> None:
    """Mock the liveness check on posting links.

    ``run`` HEAD-checks every link it is about to surface, so a test that fetches a
    board is making these requests whether it thinks about them or not.
    """
    respx.route(method="HEAD", url__startswith="https://boards.greenhouse.io/").mock(
        return_value=httpx.Response(status)
    )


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
    mock_links_live()

    result = invoke(sandbox, "run", "--dry-run", "--company", "Cognite", "--no-cache")
    assert result.exit_code == 0
    assert "dry run" in result.output
    assert "Principal Value Engineer" in result.output

    _, data_dir = sandbox
    assert not (data_dir / "jobhunt.db").exists()


@respx.mock
def test_run_stores_and_warns_about_unverified_tokens(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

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
    mock_links_live()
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


# ---- digest flow ---------------------------------------------------------


@respx.mock
def test_run_writes_a_digest(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    result = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")
    assert result.exit_code == 0
    assert "Digest:" in result.output

    _, data_dir = sandbox
    digests = list((data_dir.parent / "digests").glob("*.md"))
    assert len(digests) == 1
    assert digests[0].read_text(encoding="utf-8").startswith("# Job Digest")


@respx.mock
def test_two_runs_in_one_morning_do_not_double_surface(sandbox: tuple[Path, Path]) -> None:
    """Idempotency: the second run's digest surfaces nothing new (spec §11 phase 6)."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    first = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")
    second = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")

    assert "Digest: 1 new roles" in first.output
    assert "Digest: 0 new roles" in second.output

    _, data_dir = sandbox
    assert len(list((data_dir.parent / "digests").glob("*.md"))) == 1  # one file, overwritten


@respx.mock
def test_include_seen_resurfaces(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")
    again = invoke(
        sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm",
        "--no-closure-check", "--include-seen",
    )
    assert "Digest: 1 new roles" in again.output


@respx.mock
def test_html_format_writes_both_files(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    invoke(
        sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm",
        "--no-closure-check", "--format", "html",
    )
    _, data_dir = sandbox
    digest_dir = data_dir.parent / "digests"
    assert len(list(digest_dir.glob("*.html"))) == 1
    assert len(list(digest_dir.glob("*.md"))) == 1


@respx.mock
def test_a_dead_link_is_marked_not_dropped(sandbox: tuple[Path, Path]) -> None:
    """Spec §1: a link we couldn't verify is surfaced as [unverified], never silently cut.

    The role is still real and the company is still hiring — only the URL is doubtful.
    Dropping it would lose an opportunity to a transient 404.
    """
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live(404)

    result = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")
    assert result.exit_code == 0
    assert "Digest: 1 new roles" in result.output
    assert "did not resolve" in result.output

    _, data_dir = sandbox
    digest = next((data_dir.parent / "digests").glob("*.md")).read_text(encoding="utf-8")
    assert "[unverified]" in digest
    assert "the posting may have moved" in digest


@respx.mock
def test_link_check_can_be_skipped(sandbox: tuple[Path, Path]) -> None:
    """--no-link-check makes no liveness requests at all, so none need mocking."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))

    result = invoke(
        sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm",
        "--no-closure-check", "--no-link-check",
    )
    assert result.exit_code == 0
    assert "Digest: 1 new roles" in result.output


@respx.mock
def test_a_board_that_goes_quiet_reaches_the_digest(sandbox: tuple[Path, Path]) -> None:
    """A board that stops returning jobs must not read as a clean run."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()
    first = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")
    assert first.exit_code == 0

    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    second = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")

    assert second.exit_code == 0  # a warning, not a failure — the board may really be empty
    assert "may have stopped parsing" in second.output

    _, data_dir = sandbox
    digest = next((data_dir.parent / "digests").glob("*.md")).read_text(encoding="utf-8")
    assert "Source health" in digest
    assert "Cognite (degraded)" in digest


@respx.mock
def test_dry_run_writes_no_digest(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    invoke(sandbox, "run", "--dry-run", "--company", "Cognite", "--no-cache", "--no-llm")
    _, data_dir = sandbox
    assert not (data_dir.parent / "digests").exists()


@respx.mock
def test_missing_api_key_degrades_the_run_not_kills_it(
    sandbox: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ANTHROPIC_API_KEY means rule scores only — the digest still gets written."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()

    result = invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-closure-check")
    assert result.exit_code == 0
    assert "LLM stage unavailable" in result.output
    assert "Digest:" in result.output


@respx.mock
def test_digest_commands(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()
    invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")

    listed = invoke(sandbox, "digest", "list")
    assert listed.exit_code == 0
    assert ".md" in listed.output

    latest = invoke(sandbox, "digest", "latest")
    assert latest.exit_code == 0
    assert "# Job Digest" in latest.output

    stem = listed.output.split()[0]
    shown = invoke(sandbox, "digest", "show", stem)
    assert shown.exit_code == 0
    assert "# Job Digest" in shown.output


def test_digest_latest_with_no_digests(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "digest", "latest")
    assert result.exit_code != 0
    assert "no digests" in result.output


def test_digest_show_unknown_date(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "digest", "show", "1999-01-01")
    assert result.exit_code != 0
    assert "no digest for" in result.output


# ---- discovery -----------------------------------------------------------


@respx.mock
def test_discover_from_a_careers_page(sandbox: tuple[Path, Path]) -> None:
    respx.get("https://example.com/careers").mock(
        return_value=httpx.Response(
            200, html='<a href="https://boards.greenhouse.io/examplecorp">Jobs</a>'
        )
    )
    result = invoke(
        sandbox, "companies", "discover", "Example Corp",
        "--careers-url", "https://example.com/careers", "--no-cache",
    )
    assert result.exit_code == 0
    assert "greenhouse" in result.output
    assert "examplecorp" in result.output
    assert 'jobhunt companies add "Example Corp" --ats greenhouse --token examplecorp' in result.output


@respx.mock
def test_discover_writes_nothing(sandbox: tuple[Path, Path]) -> None:
    """A proposal is never a decision — companies.yaml must be untouched (spec §13)."""
    config_dir, _ = sandbox
    before = (config_dir / "companies.yaml").read_text(encoding="utf-8")

    respx.get("https://example.com/careers").mock(
        return_value=httpx.Response(
            200, html='<a href="https://boards.greenhouse.io/examplecorp">Jobs</a>'
        )
    )
    invoke(
        sandbox, "companies", "discover", "Example Corp",
        "--careers-url", "https://example.com/careers", "--no-cache",
    )

    assert (config_dir / "companies.yaml").read_text(encoding="utf-8") == before
    assert "Example Corp" not in invoke(sandbox, "companies", "list").output


@respx.mock
def test_discover_reports_a_token_belonging_to_someone_else(sandbox: tuple[Path, Path]) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/delta").mock(
        return_value=httpx.Response(200, json={"id": 9, "name": "Delta Air Lines"})
    )
    respx.route(host="boards-api.greenhouse.io").mock(return_value=httpx.Response(404))

    result = invoke(sandbox, "companies", "discover", "Delta", "--ats", "greenhouse", "--no-cache")
    assert result.exit_code == 0
    assert "belongs to 'Delta Air Lines'" in result.output
    assert "no proposals" in result.output


def test_discover_needs_a_target(sandbox: tuple[Path, Path]) -> None:
    result = invoke(sandbox, "companies", "discover")
    assert result.exit_code != 0
    assert "--all-unresolved" in result.output


def test_discover_careers_url_is_single_company(sandbox: tuple[Path, Path]) -> None:
    result = invoke(
        sandbox, "companies", "discover", "A Co", "B Co", "--careers-url", "https://x.example",
    )
    assert result.exit_code != 0
    assert "single company" in result.output


# ---- publishing ----------------------------------------------------------


@respx.mock
def test_publish_and_unpublish_round_trip(sandbox: tuple[Path, Path]) -> None:
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()
    invoke(
        sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm",
        "--no-closure-check", "--format", "html",
    )

    _, data_dir = sandbox
    site = data_dir.parent / "site"

    published = invoke(sandbox, "publish", "--out", str(site), "--yes")
    assert published.exit_code == 0
    assert "published 1 digest" in published.output
    assert (site / "index.html").exists()
    assert len(list(site.glob("2*.html"))) == 1

    removed = invoke(sandbox, "unpublish", "--out", str(site), "--yes")
    assert removed.exit_code == 0
    assert list(site.glob("*.html")) == []


@respx.mock
def test_publish_needs_an_html_digest(sandbox: tuple[Path, Path]) -> None:
    """A Markdown-only digest can't be published, and says what to run instead."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()
    invoke(sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm", "--no-closure-check")

    _, data_dir = sandbox
    result = invoke(sandbox, "publish", "--out", str(data_dir.parent / "site"), "--yes")

    assert result.exit_code != 0
    assert "--format html" in result.output


def test_publish_with_no_digests_at_all(sandbox: tuple[Path, Path]) -> None:
    _, data_dir = sandbox
    result = invoke(sandbox, "publish", "--out", str(data_dir.parent / "site"), "--yes")
    assert result.exit_code != 0
    assert "no digests to publish" in result.output


@respx.mock
def test_publish_warns_before_making_anything_public(sandbox: tuple[Path, Path]) -> None:
    """Declining the prompt must publish nothing."""
    respx.get(JOBS_URL).mock(return_value=httpx.Response(200, json=fixture("greenhouse_jobs.json")))
    mock_links_live()
    invoke(
        sandbox, "run", "--company", "Cognite", "--no-cache", "--no-llm",
        "--no-closure-check", "--format", "html",
    )

    config_dir, data_dir = sandbox
    site = data_dir.parent / "site"
    result = CliRunner().invoke(
        main,
        ["--config-dir", str(config_dir), "--data-dir", str(data_dir),
         "publish", "--out", str(site)],
        input="n\n",
    )

    assert result.exit_code != 0
    assert "public and search-indexable" in result.output
    assert not site.exists()


def test_unpublish_on_a_directory_that_was_never_published(sandbox: tuple[Path, Path]) -> None:
    _, data_dir = sandbox
    result = invoke(sandbox, "unpublish", "--out", str(data_dir.parent / "site"), "--yes")
    assert result.exit_code == 0
    assert "nothing published" in result.output
