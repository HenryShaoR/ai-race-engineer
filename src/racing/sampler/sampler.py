"""Generic Sampler loop decoding raw snapshots into SQLite transactions."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterable

from racing.common.canonical import CanonicalFrame, NativeCode
from racing.common.db import SamplerStatus
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.rules.damage import DamageRule
from racing.sampler.rules.flags import FlagRule
from racing.sampler.rules.fuel import FuelRule
from racing.sampler.rules.laps import LapRule
from racing.sampler.rules.pit import PitRule
from racing.sampler.rules.position import PositionRule
from racing.sampler.rules.tyres import TyreWearRule
from racing.sampler.rules.weather import WeatherRule
from racing.sampler.session_store import SessionStore
from racing.sampler.sinks.base import Sink, WriteBatch
from racing.sampler.sinks.current_state import CurrentStateSink
from racing.sampler.sinks.events import EventSink
from racing.sampler.sinks.laps import LapSink
from racing.sampler.sinks.samples import SampleSink
from racing.sampler.sinks.traces import TraceSink

logger = logging.getLogger("racing.sampler")


def default_sinks() -> list[Sink]:
    """Create the standard sampler sinks with default rules."""
    return [
        CurrentStateSink(),
        SampleSink(),
        TraceSink(),
        LapSink(),
        EventSink(rules=[FlagRule(), FuelRule(), LapRule(), PositionRule(), PitRule(), TyreWearRule(), DamageRule(), WeatherRule()]),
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
        resume_sessions: bool = True,
    ) -> None:
        self.buffer = buffer
        self.decoder = decoder
        self.conn = conn
        self.sinks = list(sinks) if sinks is not None else default_sinks()
        self.context = context or ContextTracker()
        self._clock = clock

        self.sessions = SessionStore(conn, decoder, resume=resume_sessions)
        self._waiting_logged: bool = False
        self._tick_count: int = 0

    @property
    def session_id(self) -> int | None:
        return self.sessions.session_id

    def tick(self) -> CanonicalFrame:
        """Execute one sampler tick and commit all sink writes in a single transaction."""
        self._tick_count += 1
        raw = self.buffer.snapshot()
        if not raw.slots and not raw.events:
            now = self._clock()
            if not self._waiting_logged:
                self._waiting_logged = True
                logger.info(
                    "Waiting for telemetry packets (game_id=%s, session_id=%s)...",
                    self.decoder.game_id,
                    self.session_id,
                )
            elif self._tick_count % 100 == 0:
                logger.debug("Still waiting for telemetry packets (ticks=%d)", self._tick_count)
            batch = WriteBatch()
            self.sessions.heartbeat(batch, status=SamplerStatus.WAITING, now=now)
            batch.commit(self.conn)
            return CanonicalFrame(timestamp_s=now)

        if self._waiting_logged:
            self._waiting_logged = False
            logger.info(
                "Telemetry stream active (game_id=%s, slots=%d)",
                self.decoder.game_id,
                len(raw.slots),
            )

        frame = self.decoder.decode(raw)
        new_session = self.sessions.track(frame)
        ctx = self.context.update(frame, session_id=self.session_id, new_session=new_session)

        if logger.isEnabledFor(logging.DEBUG):
            lap = frame.own_car.current_lap if frame.own_car is not None else None
            pos = frame.own_car.position if frame.own_car is not None else None
            spd = frame.own_car.speed_kph if frame.own_car is not None else None
            logger.debug(
                "Tick #%d ts=%.3f session=%s lap=%s pos=%s speed=%s slots=%d native_events=%d",
                self._tick_count,
                frame.timestamp_s,
                self.session_id,
                lap,
                pos,
                f"{spd:.1f}" if spd is not None else None,
                len(raw.slots),
                len(frame.native_events),
            )

        batch = WriteBatch()
        for sink in self.sinks:
            try:
                sink.on_frame(frame, ctx, batch)
            except Exception:
                logger.exception("Sink %s failed on tick ts=%.3f", type(sink).__name__, frame.timestamp_s)

        if self.session_id is not None and any(ev.code == NativeCode.SESSION_ENDED for ev in frame.native_events):
            logger.info("Session ended signal for session_id=%s", self.session_id)
            self.sessions.end(batch, frame.timestamp_s)

        self.sessions.heartbeat(batch, status=SamplerStatus.RUNNING, now=self._clock())
        batch.commit(self.conn)
        return frame

    def run_replay(self, *, max_ticks: int | None = None, period_s: float = 0.0) -> int:
        """Consume a ReplayBuffer end-to-end and return the number of ticks processed.

        At speed 0 the buffer is stepped record burst by record burst as fast as possible. At
        speed > 0 the buffer follows its own clock, so each tick sleeps out the rest of
        ``period_s`` (the live tick period) instead of spinning.
        """
        if not isinstance(self.buffer, ReplayBuffer):
            raise TypeError("run_replay requires a ReplayBuffer")
        paced = self.buffer.speed > 0.0 and period_s > 0.0
        ticks = 0
        with self.buffer:
            while max_ticks is None or ticks < max_ticks:
                tick_start = time.monotonic()
                if self.buffer.speed <= 0.0:
                    applied = self.buffer.step_burst()
                    if applied == 0:
                        break
                self.tick()
                ticks += 1
                if self.buffer.finished:
                    break
                if paced:
                    remaining = period_s - (time.monotonic() - tick_start)
                    if remaining > 0:
                        time.sleep(remaining)
        return ticks

    def close(self, ended_at: float | None = None) -> None:
        """Mark the current session ended and update heartbeat to stopped."""
        now = self._clock() if ended_at is None else ended_at
        batch = WriteBatch()
        self.sessions.end(batch, now)
        self.sessions.heartbeat(batch, status=SamplerStatus.STOPPED, now=now)
        batch.commit(self.conn)
        logger.info("Sampler closed (session_id=%s, status=stopped)", self.session_id)
