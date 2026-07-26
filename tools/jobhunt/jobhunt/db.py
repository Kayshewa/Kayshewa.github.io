"""SQLite persistence (spec §8).

Plain ``sqlite3`` — at a few thousand rows an ORM would be ceremony. Schema changes go
through ``MIGRATIONS``; ``user_version`` tracks where a database stands.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .logging import get_logger
from .models import Posting, PostingStatus, RunStats, SourceHealth

log = get_logger("db")

MIGRATIONS: tuple[str, ...] = (
    # v1 — initial schema
    """
    CREATE TABLE IF NOT EXISTS postings (
      id TEXT PRIMARY KEY,
      company TEXT NOT NULL,
      title TEXT NOT NULL,
      normalized_title TEXT NOT NULL,
      location TEXT,
      url TEXT NOT NULL,
      source TEXT NOT NULL,
      external_id TEXT,
      posted_at TEXT,
      first_seen TEXT NOT NULL,
      last_seen TEXT NOT NULL,
      rule_score INTEGER,
      final_score INTEGER,
      comp_low INTEGER,
      comp_high INTEGER,
      comp_source TEXT,
      status TEXT NOT NULL DEFAULT 'active',
      surfaced_at TEXT,
      company_token_verified INTEGER NOT NULL DEFAULT 0,
      flags TEXT NOT NULL DEFAULT '[]',
      payload TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_postings_company ON postings(company);
    CREATE INDEX IF NOT EXISTS idx_postings_status ON postings(status);
    CREATE INDEX IF NOT EXISTS idx_postings_last_seen ON postings(last_seen);

    CREATE TABLE IF NOT EXISTS runs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      started_at TEXT NOT NULL,
      finished_at TEXT,
      sources_ok INTEGER NOT NULL DEFAULT 0,
      sources_failed INTEGER NOT NULL DEFAULT 0,
      postings_seen INTEGER NOT NULL DEFAULT 0,
      postings_new INTEGER NOT NULL DEFAULT 0,
      errors TEXT NOT NULL DEFAULT '[]'
    );

    CREATE TABLE IF NOT EXISTS source_health (
      run_id INTEGER NOT NULL REFERENCES runs(id),
      source TEXT NOT NULL,
      company TEXT NOT NULL,
      ok INTEGER NOT NULL,
      degraded INTEGER NOT NULL DEFAULT 0,
      postings INTEGER NOT NULL DEFAULT 0,
      error TEXT
    );
    """,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class Database:
    """Thin wrapper over a sqlite3 connection. Use as a context manager."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    # ---- schema ----------------------------------------------------------

    def migrate(self) -> int:
        """Apply pending migrations. Returns the resulting schema version."""
        current = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        for version, script in enumerate(MIGRATIONS, start=1):
            if version <= current:
                continue
            log.debug("applying migration", extra={"version": version})
            self.conn.executescript(script)
            self.conn.execute(f"PRAGMA user_version = {version}")
            current = version
        self.conn.commit()
        return current

    @property
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    # ---- postings --------------------------------------------------------

    def upsert_posting(self, posting: Posting) -> bool:
        """Insert or refresh a posting. Returns True when it is new to the database.

        An existing row keeps its ``first_seen`` and ``status`` — re-seeing a posting
        must never resurrect one that was dismissed or already surfaced (spec §8).
        """
        existing = self.get_posting(posting.id)
        payload = posting.model_dump(mode="json")

        if existing is None:
            self.conn.execute(
                """
                INSERT INTO postings (
                  id, company, title, normalized_title, location, url, source, external_id,
                  posted_at, first_seen, last_seen, rule_score, final_score,
                  comp_low, comp_high, comp_source, status, company_token_verified,
                  flags, payload
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    posting.id,
                    posting.company,
                    posting.title,
                    posting.normalized_title,
                    posting.location,
                    str(posting.url),
                    posting.source,
                    posting.external_id,
                    _iso(posting.posted_at),
                    _iso(posting.first_seen),
                    _iso(posting.last_seen),
                    posting.rule_score,
                    posting.final_score,
                    posting.comp.low,
                    posting.comp.high,
                    posting.comp.source.value,
                    posting.status.value,
                    int(posting.company_token_verified),
                    json.dumps(posting.flags),
                    json.dumps(payload),
                ),
            )
            self.conn.commit()
            return True

        self.conn.execute(
            """
            UPDATE postings SET
              title = ?, normalized_title = ?, location = ?, url = ?, posted_at = ?,
              last_seen = ?, rule_score = ?, final_score = ?,
              comp_low = ?, comp_high = ?, comp_source = ?,
              company_token_verified = ?, flags = ?, payload = ?
            WHERE id = ?
            """,
            (
                posting.title,
                posting.normalized_title,
                posting.location,
                str(posting.url),
                _iso(posting.posted_at),
                _iso(posting.last_seen),
                posting.rule_score,
                posting.final_score,
                posting.comp.low,
                posting.comp.high,
                posting.comp.source.value,
                int(posting.company_token_verified),
                json.dumps(posting.flags),
                json.dumps(payload),
                posting.id,
            ),
        )
        self.conn.commit()
        return False

    def get_posting(self, posting_id: str) -> sqlite3.Row | None:
        cursor = self.conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,))
        row: sqlite3.Row | None = cursor.fetchone()
        return row

    def list_postings(
        self,
        *,
        company: str | None = None,
        status: PostingStatus | None = None,
        limit: int | None = None,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[object] = []
        if company:
            clauses.append("company = ?")
            params.append(company)
        if status:
            clauses.append("status = ?")
            params.append(status.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM postings{where} ORDER BY first_seen DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return list(self.conn.execute(sql, params).fetchall())

    def set_status(self, posting_id: str, status: PostingStatus) -> None:
        self.conn.execute(
            "UPDATE postings SET status = ? WHERE id = ?", (status.value, posting_id)
        )
        self.conn.commit()

    def mark_surfaced(self, posting_ids: Sequence[str], when: datetime | None = None) -> None:
        stamp = _iso(when or utcnow())
        self.conn.executemany(
            "UPDATE postings SET status = ?, surfaced_at = ? WHERE id = ?",
            [(PostingStatus.SURFACED.value, stamp, pid) for pid in posting_ids],
        )
        self.conn.commit()

    def seen_ids(self) -> set[str]:
        return {row["id"] for row in self.conn.execute("SELECT id FROM postings")}

    # ---- runs ------------------------------------------------------------

    def start_run(self, started_at: datetime | None = None) -> int:
        cursor = self.conn.execute(
            "INSERT INTO runs (started_at) VALUES (?)", (_iso(started_at or utcnow()),)
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)

    def finish_run(self, run_id: int, stats: RunStats) -> None:
        self.conn.execute(
            """
            UPDATE runs SET finished_at = ?, sources_ok = ?, sources_failed = ?,
                            postings_seen = ?, postings_new = ?, errors = ?
            WHERE id = ?
            """,
            (
                _iso(stats.finished_at or utcnow()),
                stats.sources_ok,
                stats.sources_failed,
                stats.postings_seen,
                stats.postings_new,
                json.dumps(stats.errors),
                run_id,
            ),
        )
        self.conn.commit()

    def record_health(self, run_id: int, health: Sequence[SourceHealth]) -> None:
        self.conn.executemany(
            """
            INSERT INTO source_health (run_id, source, company, ok, degraded, postings, error)
            VALUES (?,?,?,?,?,?,?)
            """,
            [
                (run_id, h.source, h.company, int(h.ok), int(h.degraded), h.postings, h.error)
                for h in health
            ],
        )
        self.conn.commit()

    def recent_posting_counts(
        self, company: str, source: str, *, runs: int = 5
    ) -> list[int]:
        """How many postings this source returned on its last few successful fetches.

        Only successful fetches count. A run where the board errored says nothing about
        whether the board has jobs, and letting those zeros in would mask exactly the
        regression this is here to catch.
        """
        rows = self.conn.execute(
            """
            SELECT postings FROM source_health
            WHERE company = ? AND source = ? AND ok = 1
            ORDER BY run_id DESC
            LIMIT ?
            """,
            (company, source, runs),
        ).fetchall()
        return [int(row["postings"]) for row in rows]

    def stats(self) -> dict[str, int]:
        def scalar(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])

        return {
            "postings_total": scalar("SELECT COUNT(*) FROM postings"),
            "postings_active": scalar("SELECT COUNT(*) FROM postings WHERE status='active'"),
            "postings_surfaced": scalar("SELECT COUNT(*) FROM postings WHERE status='surfaced'"),
            "postings_closed": scalar("SELECT COUNT(*) FROM postings WHERE status='closed'"),
            "postings_dismissed": scalar("SELECT COUNT(*) FROM postings WHERE status='dismissed'"),
            "companies": scalar("SELECT COUNT(DISTINCT company) FROM postings"),
            "runs": scalar("SELECT COUNT(*) FROM runs"),
        }


@contextmanager
def open_db(path: Path) -> Iterator[Database]:
    """Open, migrate, and close a database."""
    database = Database(path)
    try:
        database.migrate()
        yield database
    finally:
        database.close()
