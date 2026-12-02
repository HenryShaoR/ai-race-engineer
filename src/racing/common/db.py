"""SQLite connection management (WAL mode) and migration runner."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterator
from enum import StrEnum
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_PATTERN = re.compile(r"^(\d+)_(.+)\.sql$")


def inserted_id(cur: sqlite3.Cursor) -> int:
    """The row id an INSERT just created."""
    if cur.lastrowid is None:
        raise RuntimeError("The statement inserted no row")
    return cur.lastrowid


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


def on_conflict_update(
    table: str, keys: tuple[str, ...], columns: tuple[str, ...], *, keep_if_null: tuple[str, ...] = ()
) -> str:
    """``ON CONFLICT (keys) DO UPDATE SET`` every non-key column to the new row's value.

    A column in ``keep_if_null`` keeps its stored value when the new row has NULL there.
    """
    sets = [
        f"{col} = COALESCE(excluded.{col}, {table}.{col})" if col in keep_if_null else f"{col} = excluded.{col}"
        for col in columns
        if col not in keys
    ]
    return f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET " + ", ".join(sets)


def upsert(table: str, keys: tuple[str, ...], columns: tuple[str, ...], *, keep_if_null: tuple[str, ...] = ()) -> str:
    """``INSERT INTO table (columns) VALUES (?, ...)`` that updates the row already stored under ``keys``."""
    placeholders = ", ".join("?" for _ in columns)
    conflict = on_conflict_update(table, keys, columns, keep_if_null=keep_if_null)
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) {conflict}"


# Statements the writers share. Each process uses only those for its own tables.
CURRENT_STATE_KEYS = ("session_id", "domain")
CURRENT_STATE_COLUMNS = ("session_id", "domain", "payload", "updated_at", "seq")
UPSERT_CURRENT_STATE = upsert("current_state", CURRENT_STATE_KEYS, CURRENT_STATE_COLUMNS)
LAP_COLUMNS = (
    "session_id", "lap_number", "driver_car_index", "lap_time_ms",
    "sector1_ms", "sector2_ms", "sector3_ms", "compound",
    "fuel_start_kg", "fuel_end_kg", "is_valid", "recorded_at", "completed_game_time_s",
    "position_start", "position_end",
)
UPSERT_LAP = upsert("laps", ("session_id", "driver_car_index", "lap_number"), LAP_COLUMNS)
_SUBSCRIPTION_COLUMNS = ("session_id", "event_type", "subscribed", "params", "muted_until_lap")
UPSERT_SUBSCRIPTION = upsert("subscriptions", ("session_id", "event_type"), _SUBSCRIPTION_COLUMNS)
# Same, but a NULL ``params`` keeps the stored parameters (e.g. a mute that does not touch them).
UPSERT_SUBSCRIPTION_KEEP_PARAMS = upsert(
    "subscriptions", ("session_id", "event_type"), _SUBSCRIPTION_COLUMNS, keep_if_null=("params",)
)
UPSERT_AGENT_STATUS = upsert("agent_status", ("id",), ("id", "updated_at", "payload"))
class SamplerStatus(StrEnum):
    """The sampler's state in the heartbeat row."""

    WAITING = "waiting"  # running, no telemetry yet
    RUNNING = "running"  # sampling a game
    STOPPED = "stopped"  # shut down cleanly


UPSERT_HEARTBEAT = """
    INSERT INTO heartbeat (id, updated_at, game_id, status)
    VALUES (1, ?, ?, ?)
    ON CONFLICT (id) DO UPDATE SET
        updated_at = excluded.updated_at,
        game_id    = excluded.game_id,
        status     = excluded.status
"""
