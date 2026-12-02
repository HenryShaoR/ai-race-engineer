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


@dataclass(frozen=True)
class _LapCrossing:
    """Whether the player crossed the line this tick, and which lap that completed."""

    changed: bool = False
    completed_lap: int | None = None
    # Crossed after the chequered flag in a game that never moves the lap number on.
    final_lap_finished: bool = False
    is_final_lap: bool = False


@dataclass(frozen=True)
class _CompletedLapStart:
    """What the lap just completed started with, and its sector times."""

    fuel_kg: float | None = None
    position: int | None = None
    sector1_ms: int | None = None
    sector2_ms: int | None = None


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
        self._prune_recorded_laps(curr_car.current_lap if curr_car is not None else None)

        curr_fuel = frame.fuel.fuel_in_tank_kg if frame.fuel is not None else None
        curr_pos = curr_car.position if curr_car is not None else None
        self._lap.fill(curr_fuel, curr_pos, frame.game_time_s)

        crossing = self._lap_crossing(frame, prev_car, curr_car)
        started = self._completed_lap_start(crossing, curr_car)
        if crossing.changed:
            if crossing.completed_lap is not None:
                self._recorded_laps.add(crossing.completed_lap)
            self._lap.restart(curr_fuel, curr_pos, frame.game_time_s)
        if curr_car is not None:
            self._lap.note_sectors(curr_car)

        curr_pits = curr_car.in_pits if curr_car is not None else None
        prev_pits = prev_car.in_pits if prev_car is not None else None
        ctx = FrameContext(
            prev_frame=self._prev_frame,
            session_id=session_id,
            session_changed=session_changed,
            lap_changed=crossing.changed,
            completed_lap_number=crossing.completed_lap,
            pit_entry=prev_pits is False and curr_pits is True,
            pit_exit=prev_pits is True and curr_pits is False,
            lap_fuel_start_kg=started.fuel_kg,
            lap_position_start=started.position,
            is_final_lap=crossing.is_final_lap,
            last_sector1_ms=started.sector1_ms,
            last_sector2_ms=started.sector2_ms,
            rewound=frame.rewind is not None,
            rewind_to_game_time_s=rewind_to,
        )
        self._prev_frame = frame
        return ctx

    def _prune_recorded_laps(self, curr_lap: int | None) -> None:
        """After a rewind, the laps from the rewound future may complete again."""
        if curr_lap is not None and self._prune_recorded_laps_on_next_car:
            self._recorded_laps = {lap for lap in self._recorded_laps if lap < curr_lap}
            self._prune_recorded_laps_on_next_car = False

    def _lap_crossing(
        self, frame: CanonicalFrame, prev_car: OwnCarState | None, curr_car: OwnCarState | None
    ) -> _LapCrossing:
        """The lap number moved on, or the player finished the final lap without it moving."""
        curr_lap = curr_car.current_lap if curr_car is not None else None
        prev_lap = prev_car.current_lap if prev_car is not None else None
        if prev_lap is not None and curr_lap is not None and curr_lap > prev_lap:
            completed, final_lap_finished = prev_lap, False
        elif curr_lap is not None and self._finished_final_lap(prev_car, curr_car):
            completed, final_lap_finished = curr_lap, True
        else:
            return _LapCrossing()
        total_laps = frame.session.total_laps if frame.session is not None else None
        is_final_lap = (
            final_lap_finished
            or self._chequered.seen
            or (total_laps is not None and total_laps > 0 and completed >= total_laps)
        )
        return _LapCrossing(True, completed, final_lap_finished, is_final_lap)

    def _finished_final_lap(self, prev_car: OwnCarState | None, curr_car: OwnCarState | None) -> bool:
        """After the chequered flag: the line crossed on a lap not completed yet, its number unchanged."""
        if not self._chequered.seen or prev_car is None or curr_car is None:
            return False
        lap = curr_car.current_lap
        return (
            lap is not None
            and lap == prev_car.current_lap
            and lap not in self._recorded_laps
            and _crossed_line_without_lap_change(prev_car, curr_car)
        )

    def _completed_lap_start(self, crossing: _LapCrossing, curr_car: OwnCarState | None) -> _CompletedLapStart:
        """Read before the lap restarts. A final lap without a lap change takes the car's own sectors."""
        if not crossing.changed:
            return _CompletedLapStart()
        sector1, sector2 = self._lap.sector1_ms, self._lap.sector2_ms
        if crossing.final_lap_finished and curr_car is not None:
            sector1 = _positive(curr_car.sector1_time_ms, sector1)
            sector2 = _positive(curr_car.sector2_time_ms, sector2)
        return _CompletedLapStart(self._lap.fuel_kg, self._lap.position, sector1, sector2)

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
