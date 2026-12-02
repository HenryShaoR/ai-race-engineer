"""What the agent shares with the GUI: its event decisions, its live status and a command queue.

The agent writes decisions and status and runs commands; the GUI reads them and queues commands.
"""

from __future__ import annotations

import json
import sqlite3
from enum import StrEnum
from typing import Any

from racing.common.db import UPSERT_AGENT_STATUS, inserted_id


class CommandKind(StrEnum):
    """What the GUI asks the running agent to do."""

    TEXT_MESSAGE = "text_message"  # answer a typed message on the radio
    SAY = "say"  # read a text out in the engineer's voice
    TEST_CALLOUT = "test_callout"  # play a fixed callout
    CANCEL_SPEECH = "cancel_speech"  # stop talking


class CommandStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    EXPIRED = "expired"  # queued too long before the agent took it


COMMAND_MAX_AGE_S = 30.0


def _loads(text: str | None) -> Any:
    return json.loads(text) if text else None


class SqliteAgentStateRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ------------------------------------------------------------------ decisions

    def add_decision(self, *, session_id: int | None, event_id: int | None, event_type: str, lap: int | None,
                     created_at: float, action: str, reason: str) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO agent_decisions (session_id, event_id, event_type, lap, created_at, action, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, event_id, event_type, lap, float(created_at), action, reason),
            )
            return inserted_id(cur)

    def decisions_since(self, cursor: int, session_id: int, limit: int = 500) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM agent_decisions WHERE id > ? AND session_id = ? ORDER BY id ASC LIMIT ?",
            (int(cursor), int(session_id), max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]

    def recent_decisions(self, session_id: int, limit: int = 500) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM agent_decisions WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (int(session_id), max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def decision_tail_cursor(self, session_id: int, n: int) -> int:
        """A cursor that makes ``decisions_since`` return the session's ``n`` most recent decisions."""
        row = self._conn.execute(
            "SELECT MIN(id) FROM (SELECT id FROM agent_decisions WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
            (int(session_id), max(1, int(n))),
        ).fetchone()
        return int(row[0]) - 1 if row[0] is not None else self.max_decision_id()

    def max_decision_id(self) -> int:
        return int(self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_decisions").fetchone()[0])

    # ------------------------------------------------------------------ status

    def set_status(self, payload: dict[str, Any], updated_at: float) -> None:
        with self._conn:
            self._conn.execute(
                UPSERT_AGENT_STATUS,
                (1, float(updated_at), json.dumps(payload, separators=(",", ":"))),
            )

    def status(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT updated_at, payload FROM agent_status WHERE id = 1").fetchone()
        if row is None:
            return None
        return {"updated_at": float(row["updated_at"]), **(_loads(row["payload"]) or {})}

    # ------------------------------------------------------------------ commands

    def enqueue_command(self, kind: str, payload: dict[str, Any], created_at: float) -> int:
        """Queue a command; an unknown ``kind`` raises ValueError."""
        command_kind = CommandKind(kind)
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO agent_commands (created_at, kind, payload, status) VALUES (?, ?, ?, ?)",
                (float(created_at), command_kind, json.dumps(payload, separators=(",", ":")), CommandStatus.PENDING),
            )
            return inserted_id(cur)

    def take_pending_commands(self, now: float, max_age_s: float = COMMAND_MAX_AGE_S) -> list[dict[str, Any]]:
        """The pending commands, now marked running. Ones older than ``max_age_s`` are expired instead:
        a message typed before the agent (re)started is no longer what the driver wants."""
        with self._conn:
            self._conn.execute(
                "UPDATE agent_commands SET status = ?, completed_at = ? WHERE status = ? AND created_at < ?",
                (CommandStatus.EXPIRED, float(now), CommandStatus.PENDING, float(now) - max_age_s),
            )
            rows = self._conn.execute(
                "SELECT * FROM agent_commands WHERE status = ? ORDER BY id ASC", (CommandStatus.PENDING,)
            ).fetchall()
            if rows:
                self._conn.execute(
                    f"UPDATE agent_commands SET status = ? WHERE id IN ({','.join('?' * len(rows))})",
                    [CommandStatus.RUNNING, *(row["id"] for row in rows)],
                )
        return [self._command(row) | {"status": CommandStatus.RUNNING} for row in rows]

    def complete_command(self, command_id: int, *, ok: bool, result: Any, completed_at: float) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE agent_commands SET status = ?, result = ?, completed_at = ? WHERE id = ?",
                (CommandStatus.DONE if ok else CommandStatus.FAILED, json.dumps(result, separators=(",", ":")), float(completed_at),
                 int(command_id)),
            )

    def command(self, command_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM agent_commands WHERE id = ?", (int(command_id),)).fetchone()
        return self._command(row) if row is not None else None

    @staticmethod
    def _command(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["payload"] = _loads(out["payload"]) or {}
        out["result"] = _loads(out["result"])
        return out
