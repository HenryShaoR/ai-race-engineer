"""Read-only queries for browsing sessions and following the database live (the GUI's reads).

Rows come back as plain dicts (JSON-ready) rather than domain records: the callers display
them, they do not reason over them. Domain payloads stay as the sampler wrote them.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from racing.app.harness.records import ConversationTurnRecord, EventRecord
from racing.app.harness.repositories.sqlite import SqliteRaceRepository, _row_to_conversation_turn

_SESSION_COLUMNS = "s.id, s.session_uid, s.game_id, s.track, s.session_type, s.started_at, s.ended_at"

_SESSION_SUMMARY = f"""
    SELECT {_SESSION_COLUMNS},
           (SELECT COUNT(*) FROM laps l WHERE l.session_id = s.id) AS lap_count,
           (SELECT MIN(l.lap_time_ms) FROM laps l
             WHERE l.session_id = s.id AND l.is_valid = 1 AND l.lap_time_ms > 0) AS best_lap_ms,
           (SELECT COUNT(*) FROM events e WHERE e.session_id = s.id) AS event_count,
           (SELECT COUNT(*) FROM conversation_turns c WHERE c.session_id = s.id) AS turn_count
    FROM sessions s
"""


def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


class SqliteHistoryRepository:
    """Session listing and cursor-based reads over the sampler's and agent's tables."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._race = SqliteRaceRepository(conn)

    # ------------------------------------------------------------------ sessions

    def list_sessions(
        self, limit: int = 50, offset: int = 0, *, game_id: str | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest first, with lap/event/turn counts and the best valid lap; plus the total count."""
        where, params = ("WHERE s.game_id = ?", [game_id]) if game_id else ("", [])
        rows = self._conn.execute(
            f"{_SESSION_SUMMARY} {where} ORDER BY s.id DESC LIMIT ? OFFSET ?",
            [*params, max(1, int(limit)), max(0, int(offset))],
        ).fetchall()
        total = self._conn.execute(f"SELECT COUNT(*) FROM sessions s {where}", params).fetchone()[0]
        return [_session_dict(row) for row in rows], int(total)

    def latest_session(self) -> dict[str, Any] | None:
        """The session the sampler writes to now (the newest one)."""
        row = self._conn.execute(f"SELECT {_SESSION_COLUMNS} FROM sessions s ORDER BY s.id DESC LIMIT 1").fetchone()
        return _session_dict(row) if row is not None else None

    def heartbeat(self) -> dict[str, Any] | None:
        hb = self._race.heartbeat()
        if hb is None:
            return None
        return {"status": hb.status, "game_id": hb.game_id, "updated_at": hb.updated_at}

    # ------------------------------------------------------------------ live state

    def max_seq(self, session_id: int) -> int:
        """Highest current_state seq for the session; -1 when it has none. Resets when the sampler restarts."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), -1) FROM current_state WHERE session_id = ?", (int(session_id),)
        ).fetchone()
        return int(row[0])

    def current_rows(self, session_id: int, after_seq: int = -1) -> list[dict[str, Any]]:
        """current_state rows with seq > after_seq, payloads decoded."""
        rows = self._conn.execute(
            "SELECT domain, payload, updated_at, seq FROM current_state WHERE session_id = ? AND seq > ?",
            (int(session_id), int(after_seq)),
        ).fetchall()
        return [
            {"domain": row["domain"], "payload": json.loads(row["payload"]),
             "updated_at": float(row["updated_at"]), "seq": int(row["seq"])}
            for row in rows
        ]

    # ------------------------------------------------------------------ cursors

    def tail_cursor(self, table: str, session_id: int, n: int) -> int:
        """An id cursor that makes ``*_since`` return the session's ``n`` most recent rows."""
        if table not in {"events", "conversation_turns"}:
            raise ValueError(f"Unsupported table for a cursor: {table}")
        row = self._conn.execute(
            f"SELECT MIN(id) FROM (SELECT id FROM {table} WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
            (int(session_id), max(1, int(n))),
        ).fetchone()
        return int(row[0]) - 1 if row[0] is not None else self.max_id(table)

    def max_id(self, table: str) -> int:
        if table not in {"events", "conversation_turns"}:
            raise ValueError(f"Unsupported table for a cursor: {table}")
        return int(self._conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])

    def events_since(self, cursor: int, session_id: int, limit: int = 200) -> list[EventRecord]:
        return self._race.events_since(cursor, session_id=session_id, limit=limit)

    def turns_since(self, cursor: int, session_id: int, limit: int = 200) -> list[ConversationTurnRecord]:
        rows = self._conn.execute(
            "SELECT * FROM conversation_turns WHERE id > ? AND session_id = ? ORDER BY id ASC LIMIT ?",
            (int(cursor), int(session_id), max(1, int(limit))),
        ).fetchall()
        return [_row_to_conversation_turn(row) for row in rows]
