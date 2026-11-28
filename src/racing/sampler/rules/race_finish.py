"""RaceFinishFilter: one race_finished per race, announced when the player takes the flag.

Games raise the chequered flag when the leader finishes, which can be well before the player
crosses the line. The filter holds race_finished back until the player's final lap change (or
for at most ``max_wait_s``), and marks whether the player had finished. After the player's
finish, pit entry/exit events are dropped: some games teleport the car to the pit box.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from racing.common.canonical import CanonicalFrame, SessionType
from racing.common.events.catalog import EVENT_CATALOG, EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent

logger = logging.getLogger("racing.sampler.events")


class RaceFinishFilter:
    max_wait_s = 240.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._pending: EmittedEvent | None = None
        self._pending_gt: float | None = None
        self._pending_ts: float | None = None
        self._emitted_gt: float | None = None
        # Set once the player crosses the line on the final lap of a race.
        self._player_finished = False

    def on_rewind(self, to_game_time_s: float) -> None:
        """A flashback to before the finish undoes it."""
        if self._pending_gt is not None and to_game_time_s < self._pending_gt:
            self._pending = self._pending_gt = self._pending_ts = None
        if self._emitted_gt is not None and to_game_time_s < self._emitted_gt:
            self._emitted_gt = None

    def process(self, events: list[EmittedEvent], frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if frame.session is None or frame.session.session_type != SessionType.RACE:
            return events
        finished_now = bool(ctx.lap_changed and ctx.is_final_lap)
        # AC/ACC raise the chequered flag on the same frame the player crosses the line, so the
        # debounced race_finished arrives a frame after the final lap change: remember that the
        # player already finished instead of waiting for another lap change.
        already_finished = self._player_finished
        if finished_now:
            self._player_finished = True
        out = [kept for ev in events if (kept := self._filter(ev, frame, already_finished, finished_now)) is not None]
        released = self._release_pending(frame, finished_now)
        if released is not None:
            out.append(released)
        return out

    def _filter(
        self, ev: EmittedEvent, frame: CanonicalFrame, already_finished: bool, finished_now: bool
    ) -> EmittedEvent | None:
        if ev.event_type in (EventType.PIT_ENTRY, EventType.PIT_EXIT) and already_finished:
            return None  # after the flag some games teleport the car to the pit box
        if ev.event_type != EventType.RACE_FINISHED:
            return ev
        if self._emitted_gt is not None:
            return None
        if already_finished:
            self._emitted_gt = frame.game_time_s
            return replace(ev, payload={**ev.payload, "player_finished": True})
        if not finished_now:
            if self._pending is None:
                logger.info("Deferring race_finished until player crosses the line")
                self._pending, self._pending_gt, self._pending_ts = ev, frame.game_time_s, frame.timestamp_s
            return None
        self._emitted_gt = frame.game_time_s
        return ev

    def _release_pending(self, frame: CanonicalFrame, finished_now: bool) -> EmittedEvent | None:
        pending = self._pending
        if pending is None or self._emitted_gt is not None:
            return None
        if self._pending_gt is not None and frame.game_time_s is not None:
            waited = frame.game_time_s - self._pending_gt
        elif self._pending_ts is not None:  # games without a session clock (AC/ACC)
            waited = frame.timestamp_s - self._pending_ts
        else:
            waited = 0.0
        if not (finished_now or waited > self.max_wait_s):
            return None
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        ttl = EVENT_CATALOG[EventType.RACE_FINISHED].default_ttl_s
        self._emitted_gt = frame.game_time_s
        self._pending = self._pending_gt = self._pending_ts = None
        return replace(
            pending,
            lap=lap if lap is not None else pending.lap,
            created_at=frame.timestamp_s,
            valid_until=frame.timestamp_s + ttl if ttl else None,
            payload={**pending.payload, "player_finished": finished_now},
        )
