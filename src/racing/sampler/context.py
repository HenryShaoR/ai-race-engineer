"""Per-tick FrameContext computation shared across all sampler sinks."""

from __future__ import annotations

from dataclasses import dataclass

from racing.common.canonical import CanonicalFrame, FlagType, NativeCode, OwnCarState

_FINISH_LINE_LAP_MS_DROP = 5000


@dataclass(frozen=True)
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


class _Chequered:
    """Whether the chequered flag is out, and the game time it came out."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.seen = False
        self.game_time_s: float | None = None

    def on_rewind(self, to_game_time_s: float | None) -> None:
        if self.game_time_s is None or to_game_time_s is None or to_game_time_s < self.game_time_s:
            self.reset()

    def observe(self, frame: CanonicalFrame) -> None:
        native = any(ev.code == NativeCode.CHEQUERED_FLAG for ev in frame.native_events)
        if native or (frame.flags is not None and frame.flags.flag == FlagType.CHEQUERED):
            if not self.seen:
                self.game_time_s = frame.game_time_s
            self.seen = True


class _LapStart:
    """What the lap in progress started with: fuel, position, game time, and its sectors."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.fuel_kg: float | None = None
        self.position: int | None = None
        self.game_time_s: float | None = None
        self.sector1_ms: int | None = None
        self.sector2_ms: int | None = None

    def on_rewind(self, to_game_time_s: float | None) -> None:
        same_lap = self.game_time_s is not None and to_game_time_s is not None and to_game_time_s >= self.game_time_s
        if not same_lap:
            self.fuel_kg = self.position = self.game_time_s = None
        self.sector1_ms = self.sector2_ms = None

    def fill(self, fuel_kg: float | None, position: int | None, game_time_s: float | None) -> None:
        """Take the first known fuel and position of the lap."""
        if self.fuel_kg is None and fuel_kg is not None:
            self.fuel_kg = fuel_kg
            if self.game_time_s is None and game_time_s is not None:
                self.game_time_s = game_time_s
        if self.position is None and position is not None:
            self.position = position
            if self.game_time_s is None and game_time_s is not None:
                self.game_time_s = game_time_s

    def restart(self, fuel_kg: float | None, position: int | None, game_time_s: float | None) -> None:
        self.fuel_kg, self.position, self.game_time_s = fuel_kg, position, game_time_s
        self.sector1_ms = self.sector2_ms = None

    def note_sectors(self, car: OwnCarState) -> None:
        if car.sector1_time_ms is not None:
            self.sector1_ms = car.sector1_time_ms
        if car.sector2_time_ms is not None:
            self.sector2_ms = car.sector2_time_ms


def _crossed_line_without_lap_change(prev: OwnCarState, curr: OwnCarState) -> bool:
    """After the chequered flag some games never increment the lap: a new last-lap time or
    the lap timer wrapping shows the player crossed the line."""
    last_updated = (
        curr.last_lap_time_ms is not None and curr.last_lap_time_ms > 0
        and curr.last_lap_time_ms != prev.last_lap_time_ms
    )
    timer_wrapped = (
        prev.current_lap_time_ms is not None and curr.current_lap_time_ms is not None
        and (prev.current_lap_time_ms - curr.current_lap_time_ms) > _FINISH_LINE_LAP_MS_DROP
    )
    return last_updated or timer_wrapped


def _positive(value: int | None, fallback: int | None) -> int | None:
    return value if value is not None and value > 0 else fallback


class ContextTracker:
    """Computes session, lap, sector, fuel-start, and pit transitions once per tick."""

    def __init__(self) -> None:
        self._prev_frame: CanonicalFrame | None = None
        self._last_session_uid: str | None = None
        self._chequered = _Chequered()
        self._lap = _LapStart()
        # Laps already completed (a final lap must not complete twice); pruned after a rewind.
        self._recorded_laps: set[int] = set()
        self._prune_recorded_laps_on_next_car = False

    def update(self, frame: CanonicalFrame, *, session_id: int | None = None, new_session: bool = False) -> FrameContext:
        """Compute transitions from the previous frame to the current frame.

        ``session_id`` is the frame's sessions row; ``new_session`` when the session store just
        started or switched it (a session change even if the uid did not change).
        """
        session_changed = self._observe_session(frame) or new_session
        rewind_to = frame.rewind.to_game_time_s if frame.rewind is not None else None
        if frame.rewind is not None:
            self._on_rewind(rewind_to)
        self._chequered.observe(frame)

        prev = None if (session_changed or frame.rewind is not None) else self._prev_frame
        curr_car = frame.own_car
        prev_car = prev.own_car if prev is not None else None
        curr_lap = curr_car.current_lap if curr_car is not None else None
        prev_lap = prev_car.current_lap if prev_car is not None else None
        if curr_lap is not None and self._prune_recorded_laps_on_next_car:
            self._recorded_laps = {lap for lap in self._recorded_laps if lap < curr_lap}
            self._prune_recorded_laps_on_next_car = False

        curr_fuel = frame.fuel.fuel_in_tank_kg if frame.fuel is not None else None
        curr_pos = curr_car.position if curr_car is not None else None
        self._lap.fill(curr_fuel, curr_pos, frame.game_time_s)

        lap_incremented = prev_lap is not None and curr_lap is not None and curr_lap > prev_lap
        final_lap_finished = (
            not lap_incremented
            and self._chequered.seen
            and curr_car is not None
            and prev_car is not None
            and curr_lap is not None
            and curr_lap == prev_lap
            and curr_lap not in self._recorded_laps
            and _crossed_line_without_lap_change(prev_car, curr_car)
        )
        lap_changed = lap_incremented or final_lap_finished
        completed_lap = (prev_lap if lap_incremented else curr_lap) if lap_changed else None
        total_laps = frame.session.total_laps if frame.session is not None else None
        is_final_lap = lap_changed and (
            final_lap_finished
            or self._chequered.seen
            or (total_laps is not None and total_laps > 0 and completed_lap is not None and completed_lap >= total_laps)
        )
        if final_lap_finished:
            sector1 = _positive(curr_car.sector1_time_ms, self._lap.sector1_ms)
            sector2 = _positive(curr_car.sector2_time_ms, self._lap.sector2_ms)
        else:
            sector1 = self._lap.sector1_ms if lap_changed else None
            sector2 = self._lap.sector2_ms if lap_changed else None
        fuel_start = self._lap.fuel_kg if lap_changed else None
        position_start = self._lap.position if lap_changed else None

        if lap_changed:
            if completed_lap is not None:
                self._recorded_laps.add(completed_lap)
            self._lap.restart(curr_fuel, curr_pos, frame.game_time_s)
        if curr_car is not None:
            self._lap.note_sectors(curr_car)

        curr_pits = curr_car.in_pits if curr_car is not None else None
        prev_pits = prev_car.in_pits if prev_car is not None else None
        ctx = FrameContext(
            prev_frame=self._prev_frame,
            session_id=session_id,
            session_changed=session_changed,
            lap_changed=lap_changed,
            completed_lap_number=completed_lap,
            pit_entry=prev_pits is False and curr_pits is True,
            pit_exit=prev_pits is True and curr_pits is False,
            lap_fuel_start_kg=fuel_start,
            lap_position_start=position_start,
            is_final_lap=bool(is_final_lap),
            last_sector1_ms=sector1,
            last_sector2_ms=sector2,
            rewound=frame.rewind is not None,
            rewind_to_game_time_s=rewind_to,
        )
        self._prev_frame = frame
        return ctx

    def _observe_session(self, frame: CanonicalFrame) -> bool:
        """True on a new session uid, which resets every per-session tracker."""
        uid = frame.session.session_uid if frame.session is not None else None
        if not uid or uid == self._last_session_uid:
            return False
        self._last_session_uid = uid
        self._lap.reset()
        self._chequered.reset()
        self._recorded_laps.clear()
        self._prune_recorded_laps_on_next_car = False
        return True

    def _on_rewind(self, to_game_time_s: float | None) -> None:
        self._prev_frame = None
        self._lap.on_rewind(to_game_time_s)
        self._chequered.on_rewind(to_game_time_s)
        self._prune_recorded_laps_on_next_car = True
