"""Position change detection rule with stability debouncing and pit-stop suppression."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.neighbors import neighbor_context


class PositionRule(EventRule):
    """Emits debounced net player position changes, deferring pit-stop drops until pit exit."""

    def __init__(self, *, stable_duration_s: float = 2.0) -> None:
        self.stable_duration_s = max(0.0, float(stable_duration_s))
        self._confirmed_pos: int | None = None
        self._candidate_pos: int | None = None
        self._candidate_since_ts: float | None = None
        self._saw_pit_since_confirm: bool = False
        self._after_flashback: bool = False

    def reset(self) -> None:
        self._confirmed_pos = None
        self._candidate_pos = None
        self._candidate_since_ts = None
        self._saw_pit_since_confirm = False
        self._after_flashback = False

    def on_rewind(self, to_game_time_s: float | None) -> None:
        # Keep the confirmed position; the next change is checked against it as after a flashback.
        self._candidate_pos = None
        self._candidate_since_ts = None
        self._saw_pit_since_confirm = False
        self._after_flashback = True

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if frame.own_car is None or frame.own_car.position is None or frame.own_car.position <= 0:
            return []

        curr_pos = int(frame.own_car.position)
        in_pits = bool(frame.own_car.in_pits)

        if self._confirmed_pos is None:
            self._confirmed_pos = curr_pos
            return []

        if in_pits:
            self._saw_pit_since_confirm = True
            self._candidate_pos = None
            self._candidate_since_ts = None
            return []

        if curr_pos == self._confirmed_pos:
            self._candidate_pos = None
            self._candidate_since_ts = None
            self._saw_pit_since_confirm = False
            self._after_flashback = False
            return []

        if curr_pos != self._candidate_pos:
            self._candidate_pos = curr_pos
            self._candidate_since_ts = frame.timestamp_s

        if (
            self._candidate_since_ts is None
            or (frame.timestamp_s - self._candidate_since_ts) < self.stable_duration_s
        ):
            return []

        previous_pos = self._confirmed_pos
        after_pit = self._saw_pit_since_confirm
        after_flashback = self._after_flashback
        self._confirmed_pos = curr_pos
        self._candidate_pos = None
        self._candidate_since_ts = None
        self._saw_pit_since_confirm = False
        self._after_flashback = False

        lap = frame.own_car.current_lap
        payload: dict[str, Any] = {
            "previous_position": previous_pos,
            "new_position": curr_pos,
            "delta": previous_pos - curr_pos,
            "after_pit_stop": after_pit,
            "after_flashback": after_flashback,
        }
        payload.update(neighbor_context(frame, curr_pos))

        return [
            EmittedEvent.from_catalog(
                event_type=EventType.POSITION_CHANGED,
                lap=lap,
                created_at=frame.timestamp_s,
                dedupe_key=f"pos:{previous_pos}->{curr_pos}:{lap}",
                payload=payload,
            )
        ]
