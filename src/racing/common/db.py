"""SQLite connection management (WAL mode) and migration runner."""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Iterator

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_PATTERN = re.compile(r"^(\d+)_(.+)\.sql$")


def connect_db(
    path: Path | str,
    busy_timeout_ms: int = 5000,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode, NORMAL sync, and busy_timeout."""
    target = str(path)
    if target == ":memory:":
        conn = sqlite3.connect(target, check_same_thread=False)
    else:
        db_path = Path(target)
        if read_only:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False)

    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    if not read_only:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _iter_sql_statements(sql_text: str) -> Iterator[str]:
    """Yield complete SQL statements from a migration script while preserving transaction atomicity."""
    buffer: list[str] = []
    for line in sql_text.splitlines(keepends=True):
        stripped = line.strip()
        if not buffer and (not stripped or stripped.startswith("--")):
            continue
        buffer.append(line)
        joined = "".join(buffer)
        if sqlite3.complete_statement(joined):
            stmt = joined.strip()
            if stmt:
                yield stmt
            buffer.clear()
    remainder = "".join(buffer).strip()
    if remainder:
        yield remainder


def _discover_migrations(migrations_dir: Path = MIGRATIONS_DIR) -> list[tuple[int, str, Path]]:
    discovered: list[tuple[int, str, Path]] = []
    if not migrations_dir.exists():
        return discovered
    for entry in sorted(migrations_dir.iterdir()):
        if not entry.is_file():
            continue
        match = _MIGRATION_PATTERN.match(entry.name)
        if match:
            discovered.append((int(match.group(1)), match.group(2), entry))
    discovered.sort(key=lambda item: item[0])
    return discovered


def apply_migrations(
    conn: sqlite3.Connection,
    migrations_dir: Path = MIGRATIONS_DIR,
) -> list[int]:
    """Apply all pending SQL migrations in order and return newly applied version numbers."""
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT    NOT NULL,
                applied_at REAL    NOT NULL
            )
            """
        )

    applied_rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    applied_versions = {int(row["version"]) for row in applied_rows}

    newly_applied: list[int] = []
    for version, name, sql_path in _discover_migrations(migrations_dir):
        if version in applied_versions:
            continue
        sql_text = sql_path.read_text(encoding="utf-8")
        with conn:
            for statement in _iter_sql_statements(sql_text):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, time.time()),
            )
        newly_applied.append(version)

    return newly_applied


# Statements several writers share (sampler sinks, SessionStore, the DB simulator).
UPSERT_CURRENT_STATE = """
    INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT (session_id, domain) DO UPDATE SET
        payload    = excluded.payload,
        updated_at = excluded.updated_at,
        seq        = excluded.seq
"""
UPSERT_HEARTBEAT = """
    INSERT INTO heartbeat (id, updated_at, game_id, status)
    VALUES (1, ?, ?, ?)
    ON CONFLICT (id) DO UPDATE SET
        updated_at = excluded.updated_at,
        game_id    = excluded.game_id,
        status     = excluded.status
"""
