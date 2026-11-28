"""Per-tick FrameContext computation shared across all sampler sinks."""

from __future__ import annotations

from dataclasses import dataclass

from racing.common.canonical import CanonicalFrame, FlagType, NativeCode

_FINISH_LINE_LAP_MS_DROP = 5000


@dataclass
class FrameContext:
    """Derived per-tick state transitions computed once before fanning out to sinks."""

    prev_frame: CanonicalFrame | None = None
    session_id: int | None = None
    session_changed: bool = False
    lap_changed: bool = False
    completed_lap_number: int | None = None
    pit_entry: bool = False
    pit_exit: bool = False
    lap_fuel_start_kg: float | None = None
    lap_position_start: int | None = None
    is_final_lap: bool = False
    last_sector1_ms: int | None = None
    last_sector2_ms: int | None = None
    rewound: bool = False
    rewind_to_game_time_s: float | None = None


class ContextTracker:
    """Computes session, lap, sector, fuel-start, and pit transitions once per tick."""

    def __init__(self) -> None:
        self.session_id: int | None = None
        self._prev_frame: CanonicalFrame | None = None
        self._last_session_uid: str | None = None
        self._lap_fuel_start_kg: float | None = None
        self._lap_position_start: int | None = None
        self._lap_s1_ms: int | None = None
        self._lap_s2_ms: int | None = None
        self._chequered_seen: bool = False
        self._chequered_game_time_s: float | None = None
        self._lap_start_game_time_s: float | None = None
        self._recorded_laps: set[int] = set()
        self._prune_recorded_laps_on_next_car: bool = False

    def update(self, frame: CanonicalFrame) -> FrameContext:
        """Compute transitions from the previous frame to the current frame."""
        curr_uid = frame.session.session_uid if frame.session is not None else None
        session_changed = bool(curr_uid and curr_uid != self._last_session_uid)
        if session_changed:
            self._last_session_uid = curr_uid
            self._lap_fuel_start_kg = None
            self._lap_position_start = None
            self._lap_s1_ms = None
            self._lap_s2_ms = None
            self._chequered_seen = False
            self._chequered_game_time_s = None
            self._lap_start_game_time_s = None
            self._recorded_laps.clear()
            self._prune_recorded_laps_on_next_car = False

        rewound = frame.rewind is not None
        rewind_to_game_time_s = (
            frame.rewind.to_game_time_s if frame.rewind is not None else None
        )
        if rewound:
            self._prev_frame = None
            same_lap_rewind = (
                self._lap_start_game_time_s is not None
                and rewind_to_game_time_s is not None
                and rewind_to_game_time_s >= self._lap_start_game_time_s
            )
            if not same_lap_rewind:
                self._lap_fuel_start_kg = None
                self._lap_position_start = None
                self._lap_start_game_time_s = None
            self._lap_s1_ms = None
            self._lap_s2_ms = None
            if (
                self._chequered_game_time_s is None
                or rewind_to_game_time_s is None
                or rewind_to_game_time_s < self._chequered_game_time_s
            ):
                self._chequered_seen = False
                self._chequered_game_time_s = None
            self._prune_recorded_laps_on_next_car = True

        if any(ev.code == NativeCode.CHEQUERED_FLAG for ev in frame.native_events) or (
            frame.flags is not None and frame.flags.flag == FlagType.CHEQUERED
        ):
            if not self._chequered_seen:
                self._chequered_game_time_s = frame.game_time_s
            self._chequered_seen = True

        prev = None if (session_changed or rewound) else self._prev_frame
        curr_car = frame.own_car
        prev_car = prev.own_car if prev is not None else None
        curr_lap = curr_car.current_lap if curr_car is not None else None
        prev_lap = prev_car.current_lap if prev_car is not None else None

        if curr_lap is not None and self._prune_recorded_laps_on_next_car:
            self._recorded_laps = {lap for lap in self._recorded_laps if lap < curr_lap}
            self._prune_recorded_laps_on_next_car = False

        curr_fuel = frame.fuel.fuel_in_tank_kg if frame.fuel is not None else None
        if self._lap_fuel_start_kg is None and curr_fuel is not None:
            self._lap_fuel_start_kg = curr_fuel
            if self._lap_start_game_time_s is None and frame.game_time_s is not None:
                self._lap_start_game_time_s = frame.game_time_s

        curr_pos = curr_car.position if curr_car is not None else None
        if self._lap_position_start is None and curr_pos is not None:
            self._lap_position_start = curr_pos
            if self._lap_start_game_time_s is None and frame.game_time_s is not None:
                self._lap_start_game_time_s = frame.game_time_s

        lap_incremented = (
            prev_lap is not None
            and curr_lap is not None
            and curr_lap > prev_lap
        )
        final_lap_finished = False
        if (
            not lap_incremented
            and self._chequered_seen
            and curr_car is not None
            and prev_car is not None
            and curr_lap is not None
            and curr_lap == prev_lap
            and curr_lap not in self._recorded_laps
        ):
            curr_last_ms = curr_car.last_lap_time_ms
            prev_last_ms = prev_car.last_lap_time_ms
            last_lap_updated = (
                curr_last_ms is not None
                and curr_last_ms > 0
                and curr_last_ms != prev_last_ms
            )
            curr_ms = curr_car.current_lap_time_ms
            prev_ms = prev_car.current_lap_time_ms
            lap_timer_wrapped = (
                prev_ms is not None
                and curr_ms is not None
                and (prev_ms - curr_ms) > _FINISH_LINE_LAP_MS_DROP
            )
            final_lap_finished = last_lap_updated or lap_timer_wrapped

        lap_changed = lap_incremented or final_lap_finished
        completed_lap = (prev_lap if lap_incremented else curr_lap) if lap_changed else None
        completed_fuel_start = self._lap_fuel_start_kg if lap_changed else None
        completed_position_start = self._lap_position_start if lap_changed else None
        total_laps = frame.session.total_laps if frame.session is not None else None
        is_final_lap = bool(
            lap_changed
            and (
                final_lap_finished
                or self._chequered_seen
                or (
                    total_laps is not None
                    and total_laps > 0
                    and completed_lap is not None
                    and completed_lap >= total_laps
                )
            )
        )
        if final_lap_finished and curr_car is not None:
            completed_s1 = (
                curr_car.sector1_time_ms
                if (curr_car.sector1_time_ms is not None and curr_car.sector1_time_ms > 0)
                else self._lap_s1_ms
            )
            completed_s2 = (
                curr_car.sector2_time_ms
                if (curr_car.sector2_time_ms is not None and curr_car.sector2_time_ms > 0)
                else self._lap_s2_ms
            )
        else:
            completed_s1 = self._lap_s1_ms if lap_changed else None
            completed_s2 = self._lap_s2_ms if lap_changed else None

        if lap_changed:
            if completed_lap is not None:
                self._recorded_laps.add(completed_lap)
            self._lap_fuel_start_kg = curr_fuel
            self._lap_position_start = curr_pos
            self._lap_start_game_time_s = frame.game_time_s
            self._lap_s1_ms = None
            self._lap_s2_ms = None

        if curr_car is not None:
            if curr_car.sector1_time_ms is not None:
                self._lap_s1_ms = curr_car.sector1_time_ms
            if curr_car.sector2_time_ms is not None:
                self._lap_s2_ms = curr_car.sector2_time_ms

        curr_pits = curr_car.in_pits if curr_car is not None else None
        prev_pits = prev_car.in_pits if prev_car is not None else None
        pit_entry = prev_pits is False and curr_pits is True
        pit_exit = prev_pits is True and curr_pits is False

        ctx = FrameContext(
            prev_frame=self._prev_frame,
            session_id=self.session_id,
            session_changed=session_changed,
            lap_changed=lap_changed,
            completed_lap_number=completed_lap,
            pit_entry=pit_entry,
            pit_exit=pit_exit,
            lap_fuel_start_kg=completed_fuel_start,
            lap_position_start=completed_position_start,
            is_final_lap=is_final_lap,
            last_sector1_ms=completed_s1,
            last_sector2_ms=completed_s2,
            rewound=rewound,
            rewind_to_game_time_s=rewind_to_game_time_s,
        )
        self._prev_frame = frame
        return ctx
