"""Generic Sampler loop decoding raw snapshots into SQLite transactions."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Callable, Iterable

from racing.common.canonical import CanonicalFrame, Provenance, SessionType
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.rules.flags import FlagRule
from racing.sampler.rules.fuel import FuelRule
from racing.sampler.sinks.base import Sink, WriteBatch
from racing.sampler.sinks.current_state import CurrentStateSink
from racing.sampler.sinks.events import EventSink
from racing.sampler.sinks.laps import LapSink
from racing.sampler.sinks.samples import SampleSink

logger = logging.getLogger("racing.sampler")


def default_sinks() -> list[Sink]:
    """Create the standard four sampler sinks with default rules."""
    return [
        CurrentStateSink(),
        SampleSink(),
        LapSink(),
        EventSink(rules=[FlagRule(), FuelRule()]),
    ]


class Sampler:
    """Polls a TelemetryBuffer, decodes CanonicalFrames, and commits sink batches atomically."""

    def __init__(
        self,
        *,
        buffer: TelemetryBuffer,
        decoder: GameDecoder,
        conn: sqlite3.Connection,
        sinks: Iterable[Sink] | None = None,
        context: ContextTracker | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.buffer = buffer
        self.decoder = decoder
        self.conn = conn
        self.sinks = list(sinks) if sinks is not None else default_sinks()
        self.context = context or ContextTracker()
        self._clock = clock

        self._session_id: int | None = None
        self._current_session_uid: str | None = None

    @property
    def session_id(self) -> int | None:
        return self._session_id

    def tick(self) -> CanonicalFrame:
        """Execute one sampler tick and commit all sink writes in a single transaction."""
        raw = self.buffer.snapshot()
        if not raw.slots and not raw.events:
            now = self._clock()
            batch = WriteBatch()
            self._upsert_heartbeat(batch, status="waiting", now=now)
            batch.commit(self.conn)
            return CanonicalFrame(timestamp_s=now)

        frame = self.decoder.decode(raw)
        ctx = self.context.update(frame)

        session_switched = self._ensure_session(frame)
        if session_switched:
            ctx.session_changed = True
        ctx.session_id = self._session_id
        self.context.session_id = self._session_id

        batch = WriteBatch()
        for sink in self.sinks:
            try:
                sink.on_frame(frame, ctx, batch)
            except Exception:
                logger.exception("Sink %s failed on tick ts=%.3f", type(sink).__name__, frame.timestamp_s)

        if self._session_id is not None and any(ev.code == "SEND" for ev in frame.native_events):
            batch.add(
                "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                (frame.timestamp_s, self._session_id),
            )

        self._upsert_heartbeat(batch, status="running", now=self._clock())
        batch.commit(self.conn)
        return frame

    def run_replay(self, *, max_ticks: int | None = None) -> int:
        """Consume a ReplayBuffer end-to-end and return the number of ticks processed."""
        if not isinstance(self.buffer, ReplayBuffer):
            raise TypeError("run_replay requires a ReplayBuffer")
        ticks = 0
        with self.buffer:
            while max_ticks is None or ticks < max_ticks:
                if self.buffer.speed <= 0.0:
                    applied = self.buffer.step_burst()
                    if applied == 0:
                        break
                self.tick()
                ticks += 1
                if self.buffer.finished:
                    break
        return ticks

    def close(self, ended_at: float | None = None) -> None:
        """Mark the current session ended and update heartbeat to stopped."""
        now = self._clock() if ended_at is None else ended_at
        batch = WriteBatch()
        if self._session_id is not None:
            batch.add(
                "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                (now, self._session_id),
            )
        self._upsert_heartbeat(batch, status="stopped", now=now)
        batch.commit(self.conn)

    def _upsert_heartbeat(self, batch: WriteBatch, *, status: str, now: float) -> None:
        batch.add(
            """
            INSERT INTO heartbeat (id, updated_at, game_id, status)
            VALUES (1, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                updated_at = excluded.updated_at,
                game_id    = excluded.game_id,
                status     = excluded.status
            """,
            (now, self.decoder.game_id, status),
        )

    def _lookup_session_id(self, session_uid: str) -> int | None:
        row = self.conn.execute(
            """
            SELECT id FROM sessions
            WHERE game_id = ? AND session_uid = ?
            ORDER BY id DESC LIMIT 1
            """,
            (self.decoder.game_id, session_uid),
        ).fetchone()
        return int(row["id"]) if row is not None else None

    def _reactivate_session(
        self,
        session_id: int,
        track: str | None,
        sess_type: str,
        caps_json: str,
    ) -> None:
        self.conn.execute(
            """
            UPDATE sessions
            SET ended_at = NULL,
                track = COALESCE(?, track),
                session_type = CASE WHEN ? != 'unknown' THEN ? ELSE session_type END,
                capabilities = ?
            WHERE id = ?
            """,
            (track, sess_type, sess_type, caps_json, session_id),
        )

    def _merge_placeholder_into(self, placeholder_id: int, target_id: int) -> None:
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
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at
            )
            SELECT
                ?, lap_number, driver_car_index, lap_time_ms,
                sector1_ms, sector2_ms, sector3_ms, compound,
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at
            FROM laps WHERE session_id = ?
            """,
            (target_id, placeholder_id),
        )
        self.conn.execute("UPDATE samples SET session_id = ? WHERE session_id = ?", (target_id, placeholder_id))
        self.conn.execute("UPDATE events SET session_id = ? WHERE session_id = ?", (target_id, placeholder_id))
        self.conn.execute(
            """
            INSERT OR IGNORE INTO subscriptions (session_id, event_type, subscribed, params, muted_until_lap)
            SELECT ?, event_type, subscribed, params, muted_until_lap
            FROM subscriptions WHERE session_id = ?
            """,
            (target_id, placeholder_id),
        )
        self.conn.execute("DELETE FROM sessions WHERE id = ?", (placeholder_id,))

    def _ensure_session(self, frame: CanonicalFrame) -> bool:
        sess = frame.session
        curr_uid = sess.session_uid if (sess is not None and sess.session_uid) else None
        track = sess.track_name if sess is not None else None
        sess_type = (
            sess.session_type.value
            if sess is not None
            else SessionType.UNKNOWN.value
        )
        caps_json = json.dumps(
            {k: v.value if isinstance(v, Provenance) else str(v) for k, v in self.decoder.capabilities().items()},
            separators=(",", ":"),
        )

        if self._session_id is None:
            with self.conn:
                existing_id = self._lookup_session_id(curr_uid) if curr_uid is not None else None
                if existing_id is not None:
                    self._reactivate_session(existing_id, track, sess_type, caps_json)
                    self._session_id = existing_id
                    self._current_session_uid = curr_uid
                    return True
                cur = self.conn.execute(
                    """
                    INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (curr_uid, self.decoder.game_id, track, sess_type, frame.timestamp_s, caps_json),
                )
                self._session_id = int(cur.lastrowid)
                self._current_session_uid = curr_uid
            return True

        if curr_uid is not None and self._current_session_uid is None:
            with self.conn:
                existing_id = self._lookup_session_id(curr_uid)
                if existing_id is not None and existing_id != self._session_id:
                    self._reactivate_session(existing_id, track, sess_type, caps_json)
                    self._merge_placeholder_into(self._session_id, existing_id)
                    self._session_id = existing_id
                else:
                    self.conn.execute(
                        """
                        UPDATE sessions
                        SET session_uid = ?, track = COALESCE(?, track), session_type = ?, capabilities = ?
                        WHERE id = ?
                        """,
                        (curr_uid, track, sess_type, caps_json, self._session_id),
                    )
            self._current_session_uid = curr_uid
            return False

        if curr_uid is not None and curr_uid != self._current_session_uid:
            with self.conn:
                self.conn.execute(
                    "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                    (frame.timestamp_s, self._session_id),
                )
                existing_id = self._lookup_session_id(curr_uid)
                if existing_id is not None:
                    self._reactivate_session(existing_id, track, sess_type, caps_json)
                    self._session_id = existing_id
                else:
                    cur = self.conn.execute(
                        """
                        INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (curr_uid, self.decoder.game_id, track, sess_type, frame.timestamp_s, caps_json),
                    )
                    self._session_id = int(cur.lastrowid)
                self._current_session_uid = curr_uid
            return True

        return False
