"""EventSink: runs the event rules and persists what they emit.

Besides the configured rules it always runs NativeEventRule (events the game reports) and
FlashbackRule, then the RaceFinishFilter; it writes the events, expires the event types an
event clears, prunes events from the future after a flashback and backfills their lap.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable

from racing.common.canonical import CanonicalFrame
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.flashback import FlashbackRule
from racing.sampler.rules.native import NativeEventRule
from racing.sampler.rules.race_finish import RaceFinishFilter
from racing.sampler.sinks.base import Sink, WriteBatch

logger = logging.getLogger("racing.sampler.events")


class EventSink(Sink):
    def __init__(self, rules: Iterable[EventRule] = ()) -> None:
        self.rules = [*rules, NativeEventRule(), FlashbackRule()]
        self.finish = RaceFinishFilter()
        # A flashback recorded before the lap was known gets its lap from the next frame.
        self._pending_lap_backfill = False

    def on_frame(self, frame: CanonicalFrame, ctx: FrameContext, batch: WriteBatch) -> None:
        if ctx.session_id is None:
            return
        if ctx.session_changed:
            self._pending_lap_backfill = False
            self.finish.reset()
        if ctx.rewound and ctx.rewind_to_game_time_s is not None:
            logger.info("Flashback rewind detected (to_game_time_s=%.3f); pruning future events",
                        ctx.rewind_to_game_time_s)
            batch.add("DELETE FROM events WHERE session_id = ? AND game_time_s > ?",
                      (ctx.session_id, ctx.rewind_to_game_time_s))
            self.finish.on_rewind(ctx.rewind_to_game_time_s)

        lap = frame.own_car.current_lap if frame.own_car is not None else None
        if self._pending_lap_backfill and lap is not None:
            batch.add(
                "UPDATE events SET lap = ? WHERE session_id = ? AND type = 'flashback' AND lap IS NULL",
                (lap, ctx.session_id),
            )
            self._pending_lap_backfill = False

        emitted: list[EmittedEvent] = [ev for rule in self.rules for ev in rule.observe(frame, ctx)]
        emitted = self.finish.process(emitted, frame, ctx)
        if any(ev.event_type == EventType.FLASHBACK and ev.lap is None for ev in emitted):
            self._pending_lap_backfill = True

        for ev in emitted:
            if ev.expire_types:
                logger.debug(
                    "Expiring prior event types %s at ts=%.3f",
                    ev.expire_types,
                    ev.created_at,
                )
                placeholders = ",".join("?" for _ in ev.expire_types)
                batch.add(
                    f"""
                    UPDATE events
                    SET valid_until = ?
                    WHERE session_id = ?
                      AND type IN ({placeholders})
                      AND (valid_until IS NULL OR valid_until > ?)
                    """,
                    (
                        ev.created_at,
                        ctx.session_id,
                        *ev.expire_types,
                        ev.created_at,
                    ),
                )
            logger.info(
                "Persisted event [%s] (priority=%d, lap=%s, dedupe=%s): %s",
                ev.event_type,
                ev.priority,
                ev.lap,
                ev.dedupe_key,
                ev.payload,
            )
            batch.add(
                """
                INSERT INTO events (
                    session_id, type, priority, lap, created_at, valid_until, dedupe_key, game_time_s, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ctx.session_id,
                    ev.event_type,
                    ev.priority,
                    ev.lap,
                    ev.created_at,
                    ev.valid_until,
                    ev.dedupe_key,
                    frame.game_time_s,
                    json.dumps(ev.payload, separators=(",", ":")),
                ),
            )
