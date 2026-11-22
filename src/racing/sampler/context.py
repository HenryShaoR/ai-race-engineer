"""Per-tick FrameContext computation shared across all sampler sinks."""

from __future__ import annotations

from dataclasses import dataclass

from racing.common.canonical import CanonicalFrame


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
    last_sector1_ms: int | None = None
    last_sector2_ms: int | None = None


class ContextTracker:
    """Computes session, lap, sector, fuel-start, and pit transitions once per tick."""

    def __init__(self) -> None:
        self.session_id: int | None = None
        self._prev_frame: CanonicalFrame | None = None
        self._last_session_uid: str | None = None
        self._lap_fuel_start_kg: float | None = None
        self._lap_s1_ms: int | None = None
        self._lap_s2_ms: int | None = None

    def update(self, frame: CanonicalFrame) -> FrameContext:
        """Compute transitions from the previous frame to the current frame."""
        curr_uid = frame.session.session_uid if frame.session is not None else None
        session_changed = bool(curr_uid and curr_uid != self._last_session_uid)
        if session_changed:
            self._last_session_uid = curr_uid
            self._lap_fuel_start_kg = None
            self._lap_s1_ms = None
            self._lap_s2_ms = None

        prev = None if session_changed else self._prev_frame
        curr_lap = frame.own_car.current_lap if frame.own_car is not None else None
        prev_lap = prev.own_car.current_lap if (prev is not None and prev.own_car is not None) else None

        curr_fuel = frame.fuel.fuel_in_tank_kg if frame.fuel is not None else None
        if self._lap_fuel_start_kg is None and curr_fuel is not None:
            self._lap_fuel_start_kg = curr_fuel

        lap_changed = (
            prev_lap is not None
            and curr_lap is not None
            and curr_lap > prev_lap
        )
        completed_lap = prev_lap if lap_changed else None
        completed_fuel_start = self._lap_fuel_start_kg if lap_changed else None
        completed_s1 = self._lap_s1_ms if lap_changed else None
        completed_s2 = self._lap_s2_ms if lap_changed else None

        if lap_changed:
            self._lap_fuel_start_kg = curr_fuel
            self._lap_s1_ms = None
            self._lap_s2_ms = None

        if frame.own_car is not None:
            if frame.own_car.sector1_time_ms is not None:
                self._lap_s1_ms = frame.own_car.sector1_time_ms
            if frame.own_car.sector2_time_ms is not None:
                self._lap_s2_ms = frame.own_car.sector2_time_ms

        curr_pits = frame.own_car.in_pits if frame.own_car is not None else None
        prev_pits = prev.own_car.in_pits if (prev is not None and prev.own_car is not None) else None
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
            last_sector1_ms=completed_s1,
            last_sector2_ms=completed_s2,
        )
        self._prev_frame = frame
        return ctx
