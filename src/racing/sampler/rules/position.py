"""Position change detection rule with stability debouncing and pit-stop suppression."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, DriverStanding
from racing.common.events.catalog import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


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

    @staticmethod
    def _neighbor_context(
        frame: CanonicalFrame,
        curr_pos: int,
    ) -> dict[str, dict[str, Any]]:
        if frame.standings is None or not frame.standings.entries:
            return {}

        p_idx = frame.standings.player_car_index
        player_entry: DriverStanding | None = None
        by_pos: dict[int, DriverStanding] = {}
        for entry in frame.standings.entries:
            by_pos[entry.position] = entry
            if p_idx is not None and entry.car_index == p_idx:
                player_entry = entry
        if player_entry is None:
            player_entry = by_pos.get(curr_pos)

        result: dict[str, dict[str, Any]] = {}
        ahead = by_pos.get(curr_pos - 1)
        if ahead is not None:
            result["car_ahead"] = {
                "driver_name": ahead.driver_name,
                "position": ahead.position,
                "gap_s": player_entry.gap_to_car_ahead_s if player_entry is not None else None,
            }
        behind = by_pos.get(curr_pos + 1)
        if behind is not None:
            result["car_behind"] = {
                "driver_name": behind.driver_name,
                "position": behind.position,
                "gap_s": behind.gap_to_car_ahead_s,
            }
        return result

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed:
            self.reset()
        elif ctx.rewound:
            self._candidate_pos = None
            self._candidate_since_ts = None
            self._saw_pit_since_confirm = False
            self._after_flashback = True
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
        payload.update(self._neighbor_context(frame, curr_pos))

        spec = EVENT_CATALOG["position_changed"]
        return [
            EmittedEvent(
                event_type="position_changed",
                priority=spec.priority,
                lap=lap,
                created_at=frame.timestamp_s,
                valid_until=(
                    frame.timestamp_s + spec.default_ttl_s
                    if spec.default_ttl_s is not None
                    else None
                ),
                dedupe_key=f"pos:{previous_pos}->{curr_pos}:{lap}",
                payload=payload,
            )
        ]
