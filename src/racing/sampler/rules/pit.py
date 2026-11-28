"""Pit lane entry and exit detection rule with tyre, position, and strategy context."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, DriverStanding
from racing.common.events.catalog import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


class PitRule(EventRule):
    """Emits pit_entry and pit_exit events when the player enters or leaves the pit lane."""

    def __init__(self) -> None:
        self._entry_ts: float | None = None
        self._entry_lap: int | None = None
        self._entry_position: int | None = None
        self._entry_compound: str | None = None
        self._entry_tyre_age_laps: int | None = None
        self._stop_seq: int = 0

    def reset(self) -> None:
        self._entry_ts = None
        self._entry_lap = None
        self._entry_position = None
        self._entry_compound = None
        self._entry_tyre_age_laps = None
        self._stop_seq = 0

    def _clear_entry_state(self) -> None:
        self._entry_ts = None
        self._entry_lap = None
        self._entry_position = None
        self._entry_compound = None
        self._entry_tyre_age_laps = None

    @staticmethod
    def _tyre_snapshot(frame: CanonicalFrame) -> dict[str, Any] | None:
        if frame.tyres is None:
            return None
        compound = frame.tyres.visual_compound or frame.tyres.compound
        age_laps = frame.tyres.age_laps
        wears = [
            w
            for w in (
                frame.tyres.fl.wear_pct,
                frame.tyres.fr.wear_pct,
                frame.tyres.rl.wear_pct,
                frame.tyres.rr.wear_pct,
            )
            if w is not None
        ]
        max_wear = round(float(max(wears)), 1) if wears else None
        raw: dict[str, Any] = {
            "compound": compound,
            "age_laps": age_laps,
            "max_wear_pct": max_wear,
        }
        cleaned = {k: v for k, v in raw.items() if v is not None}
        return cleaned or None

    @staticmethod
    def _player_standing(frame: CanonicalFrame) -> DriverStanding | None:
        if frame.standings is None or not frame.standings.entries:
            return None
        p_idx = frame.standings.player_car_index
        if p_idx is not None:
            for entry in frame.standings.entries:
                if entry.car_index == p_idx:
                    return entry
        curr_pos = frame.own_car.position if frame.own_car is not None else None
        if curr_pos is not None:
            for entry in frame.standings.entries:
                if entry.position == curr_pos:
                    return entry
        return None

    @classmethod
    def _player_pit_stops(cls, frame: CanonicalFrame) -> int | None:
        entry = cls._player_standing(frame)
        return entry.pit_stops if entry is not None else None

    @staticmethod
    def _neighbor_context(
        frame: CanonicalFrame,
        curr_pos: int | None,
    ) -> dict[str, dict[str, Any]]:
        if curr_pos is None or curr_pos <= 0 or frame.standings is None or not frame.standings.entries:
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

    @staticmethod
    def _laps_remaining(frame: CanonicalFrame) -> tuple[int | None, int | None]:
        total_laps = frame.session.total_laps if frame.session is not None else None
        curr_lap = frame.own_car.current_lap if frame.own_car is not None else None
        if total_laps is not None and total_laps > 0 and curr_lap is not None:
            return int(total_laps), max(0, int(total_laps) - int(curr_lap))
        return (int(total_laps) if total_laps is not None and total_laps > 0 else None), None

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed or ctx.rewound:
            self.reset()
        if not ctx.pit_entry and not ctx.pit_exit:
            return []

        own = frame.own_car
        lap = own.current_lap if own is not None else None
        pos = int(own.position) if (own is not None and own.position is not None and own.position > 0) else None
        total_laps, laps_remaining = self._laps_remaining(frame)
        pit_stops = self._player_pit_stops(frame)
        tyres = self._tyre_snapshot(frame)
        compound = tyres.get("compound") if tyres is not None else None
        age_laps = tyres.get("age_laps") if tyres is not None else None
        fuel_rem_laps = (
            round(float(frame.fuel.fuel_remaining_laps), 2)
            if (frame.fuel is not None and frame.fuel.fuel_remaining_laps is not None)
            else None
        )
        fuel_margin_laps = (
            round(float(frame.fuel.fuel_margin_laps), 2)
            if (frame.fuel is not None and frame.fuel.fuel_margin_laps is not None)
            else None
        )
        neighbors = self._neighbor_context(frame, pos)

        emitted: list[EmittedEvent] = []

        if ctx.pit_entry:
            self._stop_seq += 1
            self._entry_ts = frame.timestamp_s
            self._entry_lap = lap
            self._entry_position = pos
            self._entry_compound = compound
            self._entry_tyre_age_laps = age_laps

            wing_fl = (
                round(float(own.wing_damage_fl_pct), 1)
                if (own is not None and own.wing_damage_fl_pct is not None and own.wing_damage_fl_pct > 0.0)
                else None
            )
            wing_fr = (
                round(float(own.wing_damage_fr_pct), 1)
                if (own is not None and own.wing_damage_fr_pct is not None and own.wing_damage_fr_pct > 0.0)
                else None
            )

            raw_payload: dict[str, Any] = {
                "lap": lap,
                "position": pos,
                "total_laps": total_laps,
                "laps_remaining": laps_remaining,
                "pit_stops": pit_stops,
                "tyres": tyres,
                "fuel_remaining_laps": fuel_rem_laps,
                "fuel_margin_laps": fuel_margin_laps,
                "wing_damage_fl_pct": wing_fl,
                "wing_damage_fr_pct": wing_fr,
            }
            payload = {k: v for k, v in raw_payload.items() if v is not None}
            payload.update(neighbors)

            spec = EVENT_CATALOG["pit_entry"]
            emitted.append(
                EmittedEvent(
                    event_type="pit_entry",
                    priority=spec.priority,
                    lap=lap,
                    created_at=frame.timestamp_s,
                    valid_until=(
                        frame.timestamp_s + spec.default_ttl_s
                        if spec.default_ttl_s is not None
                        else None
                    ),
                    dedupe_key=f"pit_entry:{self._stop_seq}:{lap}",
                    payload=payload,
                )
            )

        if ctx.pit_exit:
            pit_lane_duration_s = (
                round(frame.timestamp_s - self._entry_ts, 1)
                if (self._entry_ts is not None and frame.timestamp_s >= self._entry_ts)
                else None
            )
            position_before_pit = self._entry_position
            position_delta = (
                (position_before_pit - pos)
                if (position_before_pit is not None and pos is not None)
                else None
            )
            previous_compound = self._entry_compound

            tyre_changed: bool | None = None
            if previous_compound is not None and compound is not None and compound != previous_compound:
                tyre_changed = True
            elif (
                age_laps is not None
                and self._entry_tyre_age_laps is not None
                and age_laps < self._entry_tyre_age_laps
            ):
                tyre_changed = True
            elif (
                age_laps == 0
                and self._entry_tyre_age_laps is not None
                and self._entry_tyre_age_laps > 0
            ):
                tyre_changed = True
            elif (
                previous_compound is not None
                and compound is not None
                and compound == previous_compound
                and (
                    self._entry_tyre_age_laps is None
                    or age_laps is None
                    or age_laps >= self._entry_tyre_age_laps
                )
            ):
                tyre_changed = False

            self._clear_entry_state()

            raw_payload = {
                "lap": lap,
                "position": pos,
                "position_before_pit": position_before_pit,
                "position_delta": position_delta,
                "pit_lane_duration_s": pit_lane_duration_s,
                "pit_stops": pit_stops,
                "total_laps": total_laps,
                "laps_remaining": laps_remaining,
                "previous_compound": previous_compound,
                "tyre_changed": tyre_changed,
                "tyres": tyres,
                "fuel_remaining_laps": fuel_rem_laps,
                "fuel_margin_laps": fuel_margin_laps,
            }
            payload = {k: v for k, v in raw_payload.items() if v is not None}
            payload.update(neighbors)

            spec = EVENT_CATALOG["pit_exit"]
            emitted.append(
                EmittedEvent(
                    event_type="pit_exit",
                    priority=spec.priority,
                    lap=lap,
                    created_at=frame.timestamp_s,
                    valid_until=(
                        frame.timestamp_s + spec.default_ttl_s
                        if spec.default_ttl_s is not None
                        else None
                    ),
                    dedupe_key=f"pit_exit:{self._stop_seq}:{lap}",
                    payload=payload,
                )
            )

        return emitted
