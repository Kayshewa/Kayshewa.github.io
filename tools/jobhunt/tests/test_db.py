from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobhunt.db import MIGRATIONS, Database, open_db
from jobhunt.models import CompRange, CompSource, Posting, PostingStatus, RunStats, SourceHealth

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def make_posting(**overrides: object) -> Posting:
    defaults: dict[str, object] = {
        "id": "a" * 64,
        "company": "Example Corp",
        "title": "Principal Value Engineer",
        "normalized_title": "principal value engineer",
        "location": "Houston, TX",
        "url": "https://boards.greenhouse.io/examplecorp/jobs/1",
        "source": "greenhouse",
        "external_id": "1",
        "posted_at": NOW - timedelta(days=3),
        "first_seen": NOW,
        "last_seen": NOW,
        "comp": CompRange(low=210000, high=260000, source=CompSource.PUBLISHED),
    }
    defaults.update(overrides)
    return Posting.model_validate(defaults)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "jobhunt.db")
    database.migrate()
    try:
        yield database
    finally:
        database.close()


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "jobhunt.db"
    with open_db(path) as first:
        version = first.schema_version
    assert version == len(MIGRATIONS)
    with open_db(path) as second:
        assert second.schema_version == version


def test_creates_parent_directory(tmp_path: Path) -> None:
    with open_db(tmp_path / "nested" / "deeper" / "jobhunt.db") as database:
        assert database.stats()["postings_total"] == 0


def test_insert_then_update(db: Database) -> None:
    posting = make_posting()
    assert db.upsert_posting(posting) is True
    assert db.upsert_posting(posting) is False
    assert db.stats()["postings_total"] == 1


def test_reseeing_preserves_first_seen_and_status(db: Database) -> None:
    db.upsert_posting(make_posting())
    db.set_status("a" * 64, PostingStatus.SURFACED)

    later = NOW + timedelta(days=2)
    db.upsert_posting(make_posting(first_seen=later, last_seen=later, title="Retitled Role"))

    row = db.get_posting("a" * 64)
    assert row is not None
    assert row["first_seen"] == NOW.isoformat()      # original, not the re-fetch
    assert row["last_seen"] == later.isoformat()
    assert row["title"] == "Retitled Role"
    assert row["status"] == PostingStatus.SURFACED.value  # never resurrected to active


def test_dismissed_stays_dismissed(db: Database) -> None:
    db.upsert_posting(make_posting())
    db.set_status("a" * 64, PostingStatus.DISMISSED)
    db.upsert_posting(make_posting())
    row = db.get_posting("a" * 64)
    assert row is not None
    assert row["status"] == PostingStatus.DISMISSED.value


def test_comp_columns_written(db: Database) -> None:
    db.upsert_posting(make_posting())
    row = db.get_posting("a" * 64)
    assert row is not None
    assert row["comp_low"] == 210000
    assert row["comp_high"] == 260000
    assert row["comp_source"] == "published"


def test_unknown_comp_stays_null(db: Database) -> None:
    db.upsert_posting(make_posting(comp=CompRange()))
    row = db.get_posting("a" * 64)
    assert row is not None
    assert row["comp_low"] is None
    assert row["comp_high"] is None
    assert row["comp_source"] == "unknown"


def test_list_and_filter(db: Database) -> None:
    db.upsert_posting(make_posting())
    db.upsert_posting(make_posting(id="b" * 64, company="Cognite", external_id="2"))
    assert len(db.list_postings()) == 2
    assert len(db.list_postings(company="Cognite")) == 1
    assert len(db.list_postings(limit=1)) == 1
    db.set_status("b" * 64, PostingStatus.CLOSED)
    assert len(db.list_postings(status=PostingStatus.CLOSED)) == 1


def test_seen_ids(db: Database) -> None:
    db.upsert_posting(make_posting())
    assert db.seen_ids() == {"a" * 64}


def test_mark_surfaced(db: Database) -> None:
    db.upsert_posting(make_posting())
    db.mark_surfaced(["a" * 64], when=NOW)
    row = db.get_posting("a" * 64)
    assert row is not None
    assert row["status"] == PostingStatus.SURFACED.value
    assert row["surfaced_at"] == NOW.isoformat()


def test_run_lifecycle(db: Database) -> None:
    run_id = db.start_run(NOW)
    db.record_health(
        run_id,
        [
            SourceHealth(source="greenhouse", company="Example Corp", ok=True, postings=4),
            SourceHealth(
                source="greenhouse", company="Broken Co", ok=False, degraded=True, error="404"
            ),
        ],
    )
    db.finish_run(
        run_id,
        RunStats(
            started_at=NOW,
            finished_at=NOW + timedelta(seconds=42),
            sources_ok=1,
            sources_failed=1,
            postings_seen=4,
            postings_new=4,
            errors=["Broken Co: 404"],
        ),
    )

    row = db.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert row["sources_ok"] == 1
    assert row["sources_failed"] == 1
    assert row["postings_new"] == 4
    assert "Broken Co" in row["errors"]

    health = db.conn.execute(
        "SELECT * FROM source_health WHERE run_id = ? ORDER BY company", (run_id,)
    ).fetchall()
    assert len(health) == 2
    assert health[0]["company"] == "Broken Co"
    assert health[0]["degraded"] == 1


def test_stats_counts_by_status(db: Database) -> None:
    db.upsert_posting(make_posting())
    db.upsert_posting(make_posting(id="b" * 64, external_id="2"))
    db.set_status("b" * 64, PostingStatus.CLOSED)
    stats = db.stats()
    assert stats["postings_total"] == 2
    assert stats["postings_active"] == 1
    assert stats["postings_closed"] == 1
    assert stats["companies"] == 1
