"""EventSink: persists rule-derived and native events and expires paired start events."""

from __future__ import annotations

from dataclasses import replace
import json
import logging
from typing import Iterable

from racing.common.canonical import CanonicalFrame, NativeEvent, SessionType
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
            dedupe_key=f"native:PENA:{native.timestamp_s:.3f}:{native.payload.get('penalty_type')}",
            payload={"native_code": native.code, **native.payload},
        )
    if native.code in ("DTSV", "SGSV"):
        # F1: drive-through / stop-go served by the player (DTSV has no details, SGSV carries
        # vehicle_index). ACC emits the same codes when its active penalty clears.
        if native.payload.get("is_player") is False:
            return None
        spec = EVENT_CATALOG["penalty_served"]
        return EmittedEvent(
            event_type="penalty_served",
            priority=spec.priority,
            lap=lap,
            created_at=native.timestamp_s,
            valid_until=native.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None,
            dedupe_key=f"native:{native.code}:{native.timestamp_s:.3f}",
            payload={
                "native_code": native.code,
                "penalty": "drive_through" if native.code == "DTSV" else "stop_go",
                **native.payload,
            },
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
        self._pending_finish: EmittedEvent | None = None
        self._pending_finish_gt: float | None = None
        self._finish_emitted_gt: float | None = None
        self._pending_finish_ts: float | None = None
        # Set once the player crosses the line on the final lap of a race.
        self._player_finished: bool = False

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
            self._pending_finish = None
            self._pending_finish_gt = None
            self._pending_finish_ts = None
            self._finish_emitted_gt = None
            self._player_finished = False

        if ctx.rewound and ctx.rewind_to_game_time_s is not None:
            logger.info(
                "Flashback rewind detected (to_game_time_s=%.3f); pruning future events",
                ctx.rewind_to_game_time_s,
            )
            batch.add(
                "DELETE FROM events WHERE session_id = ? AND game_time_s > ?",
                (ctx.session_id, ctx.rewind_to_game_time_s),
            )
            if (
                self._pending_finish_gt is not None
                and ctx.rewind_to_game_time_s < self._pending_finish_gt
            ):
                self._pending_finish = None
                self._pending_finish_gt = None
                self._pending_finish_ts = None
            if (
                self._finish_emitted_gt is not None
                and ctx.rewind_to_game_time_s < self._finish_emitted_gt
            ):
                self._finish_emitted_gt = None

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

        is_race = frame.session is not None and frame.session.session_type == SessionType.RACE
        finished_now = bool(ctx.lap_changed and ctx.is_final_lap)
        if is_race:
            # AC/ACC raise the chequered flag on the same frame the player crosses the line, so the
            # debounced race_finished arrives a frame after the final lap change: remember that the
            # player already finished instead of waiting for another lap change.
            already_finished = self._player_finished
            if finished_now:
                self._player_finished = True
            filtered: list[EmittedEvent] = []
            for ev in emitted:
                if ev.event_type in ("pit_entry", "pit_exit") and already_finished:
                    # After the flag some games teleport the car to the pit box; not a pit stop.
                    continue
                if ev.event_type != "race_finished":
                    filtered.append(ev)
                    continue
                if self._finish_emitted_gt is not None:
                    continue
                if already_finished:
                    self._finish_emitted_gt = frame.game_time_s
                    filtered.append(replace(ev, payload={**ev.payload, "player_finished": True}))
                    continue
                if not finished_now:
                    if self._pending_finish is None:
                        logger.info("Deferring race_finished until player crosses the line")
                        self._pending_finish = ev
                        self._pending_finish_gt = frame.game_time_s
                        self._pending_finish_ts = frame.timestamp_s
                    continue
                self._finish_emitted_gt = frame.game_time_s
                filtered.append(ev)
            emitted = filtered

            if self._pending_finish is not None and self._finish_emitted_gt is None:
                if self._pending_finish_gt is not None and frame.game_time_s is not None:
                    waited = frame.game_time_s - self._pending_finish_gt
                elif self._pending_finish_ts is not None:  # games without a session clock (AC/ACC)
                    waited = frame.timestamp_s - self._pending_finish_ts
                else:
                    waited = 0.0
                timeout_elapsed = waited > 240.0
                if finished_now or timeout_elapsed:
                    ttl = EVENT_CATALOG["race_finished"].default_ttl_s
                    valid_until = frame.timestamp_s + ttl if ttl else None
                    released = replace(
                        self._pending_finish,
                        lap=lap if lap is not None else self._pending_finish.lap,
                        created_at=frame.timestamp_s,
                        valid_until=valid_until,
                        payload={
                            **self._pending_finish.payload,
                            "player_finished": finished_now,
                        },
                    )
                    emitted.append(released)
                    self._finish_emitted_gt = frame.game_time_s
                    self._pending_finish = None
                    self._pending_finish_gt = None
                    self._pending_finish_ts = None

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
