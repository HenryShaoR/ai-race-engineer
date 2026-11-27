"""EventSink: persists rule-derived and native events and expires paired start events."""

from __future__ import annotations

import json
import logging
from typing import Iterable

from racing.common.canonical import CanonicalFrame, NativeEvent
from racing.common.event_types import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.sinks.base import Sink, WriteBatch

logger = logging.getLogger("racing.sampler.events")


def _map_native_event(native: NativeEvent, lap: int | None) -> EmittedEvent | None:
    if native.code == "CHQF":
        spec = EVENT_CATALOG["race_finished"]
        return EmittedEvent(
            event_type="race_finished",
            priority=spec.priority,
            lap=lap,
            created_at=native.timestamp_s,
            valid_until=native.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None,
            dedupe_key="native:CHQF",
            payload={"native_code": native.code, **native.payload},
        )
    if native.code == "RDFL":
        spec = EVENT_CATALOG["red_flag"]
        return EmittedEvent(
            event_type="red_flag",
            priority=spec.priority,
            lap=lap,
            created_at=native.timestamp_s,
            valid_until=native.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None,
            dedupe_key=f"native:RDFL:{lap}",
            payload={"native_code": native.code, **native.payload},
            expire_types=("yellow_flag",),
        )
    if native.code == "PENA":
        spec = EVENT_CATALOG["penalty_issued"]
        return EmittedEvent(
            event_type="penalty_issued",
            priority=spec.priority,
            lap=native.payload.get("lap", lap),
            created_at=native.timestamp_s,
            valid_until=native.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None,
            dedupe_key=f"native:PENA:{native.timestamp_s:.3f}",
            payload={"native_code": native.code, **native.payload},
        )
    if native.code in ("DRSE", "DRSD", "OVEN", "OVDI", "PMEN", "PMDI"):
        spec = EVENT_CATALOG["drs_state_changed"]
        payload = {
            "enabled": native.code in ("DRSE", "OVEN"),
            "native_code": native.code,
            **native.payload,
        }
        return EmittedEvent(
            event_type="drs_state_changed",
            priority=spec.priority,
            lap=lap,
            created_at=native.timestamp_s,
            valid_until=native.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None,
            dedupe_key=f"native:{native.code}:{lap}",
            payload=payload,
        )
    return None


class EventSink(Sink):
    """Evaluates EventRules, converts native events, and writes rows to the events table."""

    def __init__(self, rules: Iterable[EventRule] = ()) -> None:
        self.rules = list(rules)
        self._pending_lap_backfill: bool = False

    def on_frame(
        self,
        frame: CanonicalFrame,
        ctx: FrameContext,
        batch: WriteBatch,
    ) -> None:
        if ctx.session_id is None:
            return
        if ctx.session_changed:
            self._pending_lap_backfill = False

        if ctx.rewound and ctx.rewind_to_game_time_s is not None:
            logger.info(
                "Flashback rewind detected (to_game_time_s=%.3f); pruning future events",
                ctx.rewind_to_game_time_s,
            )
            batch.add(
                "DELETE FROM events WHERE session_id = ? AND game_time_s > ?",
                (ctx.session_id, ctx.rewind_to_game_time_s),
            )

        lap = frame.own_car.current_lap if frame.own_car is not None else None
        if self._pending_lap_backfill and lap is not None:
            batch.add(
                "UPDATE events SET lap = ? WHERE session_id = ? AND type = 'flashback' AND lap IS NULL",
                (lap, ctx.session_id),
            )
            self._pending_lap_backfill = False

        emitted: list[EmittedEvent] = []
        for rule in self.rules:
            emitted.extend(rule.evaluate(frame, ctx))

        for native in frame.native_events:
            mapped = _map_native_event(native, lap)
            if mapped is not None:
                emitted.append(mapped)

        if frame.rewind is not None:
            if lap is None:
                self._pending_lap_backfill = True
            spec = EVENT_CATALOG["flashback"]
            emitted.append(
                EmittedEvent(
                    event_type="flashback",
                    priority=spec.priority,
                    lap=lap,
                    created_at=frame.timestamp_s,
                    valid_until=(
                        frame.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None
                    ),
                    dedupe_key=f"flashback:{frame.rewind.to_game_time_s:.3f}",
                    payload={
                        "from_game_time_s": round(frame.rewind.from_game_time_s, 3),
                        "to_game_time_s": round(frame.rewind.to_game_time_s, 3),
                        "to_frame_id": frame.rewind.to_frame_id,
                        "source": frame.rewind.source,
                    },
                )
            )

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
