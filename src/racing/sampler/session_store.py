"""SessionStore: the sampler's rows in ``sessions`` and ``heartbeat``.

Each frame's session uid is mapped to a ``sessions`` row:

- the first frame starts a session, or reactivates the stored one with the same uid (a
  sampler restart mid-session);
- frames before the game reports a uid go to a placeholder row; when the uid arrives the
  placeholder is either given the uid, or merged into the stored session with that uid;
- a new uid ends the current session and starts (or reactivates) the next one.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Mapping

from racing.common.canonical import CanonicalFrame, Provenance, SessionType
from racing.common.db import UPSERT_HEARTBEAT
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.sinks.base import WriteBatch

logger = logging.getLogger("racing.sampler")

_END_SESSION = "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?"


@dataclass(frozen=True)
class _SessionMeta:
    uid: str | None
    track: str | None
    session_type: str
    capabilities: str  # JSON

    @classmethod
    def of(cls, frame: CanonicalFrame, capabilities: Mapping[str, Provenance]) -> _SessionMeta:
        sess = frame.session
        return cls(
            uid=sess.session_uid if sess is not None and sess.session_uid else None,
            track=sess.track_name if sess is not None else None,
            session_type=sess.session_type.value if sess is not None else SessionType.UNKNOWN.value,
            capabilities=json.dumps(
                {k: v.value if isinstance(v, Provenance) else str(v) for k, v in capabilities.items()},
                separators=(",", ":"),
            ),
        )


class SessionStore:
    """Owns the current session row for one game (see the module docstring)."""

    def __init__(self, conn: sqlite3.Connection, decoder: GameDecoder, *, resume: bool = True) -> None:
        self.conn = conn
        # False: never continue a stored session with the same uid (importing a recording must not
        # append to an earlier replay of it), always start a new one.
        self.resume = resume
        self.decoder = decoder  # its game_id can settle after the first packets (F1 auto-detect)
        self.session_id: int | None = None
        self._uid: str | None = None

    # ------------------------------------------------------------------ per frame

    @property
    def game_id(self) -> str:
        return self.decoder.game_id

    def track(self, frame: CanonicalFrame) -> bool:
        """Map the frame to a session row; True when the current session changed."""
        meta = _SessionMeta.of(frame, self.decoder.capabilities())
        if self.session_id is None:
            with self.conn:
                self._start(meta, frame.timestamp_s)
            return True
        if meta.uid is not None and self._uid is None:
            with self.conn:
                self._adopt_uid(meta)
            return False
        if meta.uid is not None and meta.uid != self._uid:
            prev_id, prev_uid = self.session_id, self._uid
            with self.conn:
                self.conn.execute(_END_SESSION, (frame.timestamp_s, self.session_id))
                self._start(meta, frame.timestamp_s)
            logger.info(
                "Switched session %s (uid=%s) -> %s (uid=%s, track=%s, type=%s)",
                prev_id, prev_uid, self.session_id, meta.uid, meta.track, meta.session_type,
            )
            return True
        return False

    def end(self, batch: WriteBatch, ended_at: float) -> None:
        if self.session_id is not None:
            batch.add(_END_SESSION, (ended_at, self.session_id))

    def heartbeat(self, batch: WriteBatch, *, status: str, now: float) -> None:
        batch.add(UPSERT_HEARTBEAT, (now, self.game_id, status))

    # ------------------------------------------------------------------ steps

    def _start(self, meta: _SessionMeta, started_at: float) -> None:
        """Reactivate the stored session with this uid, or insert a new one."""
        existing = self._lookup(meta.uid) if meta.uid is not None else None
        if existing is not None:
            self._reactivate(existing, meta)
            self.session_id = existing
            verb = "Reactivated"
        else:
            cur = self.conn.execute(
                """
                INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (meta.uid, self.game_id, meta.track, meta.session_type, started_at, meta.capabilities),
            )
            self.session_id = int(cur.lastrowid)
            verb = "Started"
        self._uid = meta.uid
        logger.info(
            "%s session id=%d uid=%s (game=%s, track=%s, type=%s)",
            verb, self.session_id, meta.uid, self.game_id, meta.track, meta.session_type,
        )

    def _adopt_uid(self, meta: _SessionMeta) -> None:
        """The placeholder session learns its uid: merge it into a stored session or label it."""
        placeholder = self.session_id
        existing = self._lookup(meta.uid)
        if existing is not None and existing != placeholder:
            self._reactivate(existing, meta)
            self._merge_placeholder_into(placeholder, existing)
            self.session_id = existing
            logger.debug("Merged placeholder session id=%d into session id=%d (uid=%s)",
                         placeholder, existing, meta.uid)
        else:
            self.conn.execute(
                """
                UPDATE sessions
                SET session_uid = ?, track = COALESCE(?, track), session_type = ?, capabilities = ?
                WHERE id = ?
                """,
                (meta.uid, meta.track, meta.session_type, meta.capabilities, placeholder),
            )
            logger.debug("Backfilled session metadata id=%d uid=%s track=%s type=%s",
                         placeholder, meta.uid, meta.track, meta.session_type)
        self._uid = meta.uid

    def _lookup(self, session_uid: str) -> int | None:
        if not self.resume:
            return None
        row = self.conn.execute(
            "SELECT id FROM sessions WHERE game_id = ? AND session_uid = ? ORDER BY id DESC LIMIT 1",
            (self.game_id, session_uid),
        ).fetchone()
        return int(row["id"]) if row is not None else None

    def _reactivate(self, session_id: int, meta: _SessionMeta) -> None:
        self.conn.execute(
            """
            UPDATE sessions
            SET ended_at = NULL,
                track = COALESCE(?, track),
                session_type = CASE WHEN ? != 'unknown' THEN ? ELSE session_type END,
                capabilities = ?
            WHERE id = ?
            """,
            (meta.track, meta.session_type, meta.session_type, meta.capabilities, session_id),
        )

    def _merge_placeholder_into(self, placeholder_id: int, target_id: int) -> None:
        """Move the placeholder's rows into the stored session, then delete the placeholder.

        This is the one place the sampler writes app-owned tables (conversation_turns,
        subscriptions): rows the app wrote while the placeholder was active would otherwise be
        orphaned or cascade-deleted. See IMPLEMENTATION_PLAN.md section 6, "Ownership".
        """
        self.conn.execute(
            """
            INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
            SELECT ?, domain, payload, updated_at, seq
            FROM current_state WHERE session_id = ?
            ON CONFLICT (session_id, domain) DO UPDATE SET
                payload    = excluded.payload,
                updated_at = excluded.updated_at,
                seq        = excluded.seq
            """,
            (target_id, placeholder_id),
        )
        self.conn.execute(
            """
            INSERT OR IGNORE INTO laps (
                session_id, lap_number, driver_car_index, lap_time_ms,
                sector1_ms, sector2_ms, sector3_ms, compound,
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at,
                completed_game_time_s, position_start, position_end
            )
            SELECT
                ?, lap_number, driver_car_index, lap_time_ms,
                sector1_ms, sector2_ms, sector3_ms, compound,
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at,
                completed_game_time_s, position_start, position_end
            FROM laps WHERE session_id = ?
            """,
            (target_id, placeholder_id),
        )
        for table in ("samples", "traces", "events", "conversation_turns", "agent_decisions"):
            self.conn.execute(f"UPDATE {table} SET session_id = ? WHERE session_id = ?", (target_id, placeholder_id))
        self.conn.execute(
            """
            INSERT OR IGNORE INTO subscriptions (session_id, event_type, subscribed, params, muted_until_lap)
            SELECT ?, event_type, subscribed, params, muted_until_lap
            FROM subscriptions WHERE session_id = ?
            """,
            (target_id, placeholder_id),
        )
        self.conn.execute("DELETE FROM sessions WHERE id = ?", (placeholder_id,))
