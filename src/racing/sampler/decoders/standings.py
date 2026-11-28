"""Game-agnostic standings logic for sources that report every car's progress.

Used by ACC (broadcasting API) and AC (our in-game app). A game adapter turns its own per-car
data into ``CarSample`` values; ``StandingsTracker`` turns those into canonical
``DriverStanding`` entries with time gaps, and tracks the player's lap validity.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from racing.common.canonical import DriverStanding


@dataclass(frozen=True)
class CarSample:
    """One car's state from a multi-car source."""

    car_index: int
    position: int  # 1-based; 0 or less = not classified
    laps: int  # completed laps
    spline: float  # 0..1 position on the lap
    last_ms: int | None = None
    best_ms: int | None = None
    in_pits: bool = False
    name: str | None = None
    current_invalid: bool = False  # lap in progress has been invalidated
    last_invalid: bool = False  # last completed lap was flagged invalid (if the source says so)


# --------------------------------------------------------------------------------------
# Gaps
# --------------------------------------------------------------------------------------


@dataclass
class _CarTrace:
    last_progress: float | None = None
    last_time: float | None = None
    crossings: dict[int, float] = field(default_factory=dict)  # bucket -> time first reached
    frozen: bool = False  # finished: progress and time stay at the finish line


class SplineGapTracker:
    """Time gaps from race progress (laps + spline position), the way timing screens do it.

    For every car it records when it first reached each of ``buckets`` points per lap. The gap
    from car X to car Y (ahead) is the time X reached its current progress minus the time Y
    reached the same progress. Times between bucket points are interpolated.
    """

    def __init__(self, buckets: int = 500, keep_laps: float = 3.0) -> None:
        self.buckets = buckets
        self.keep_laps = keep_laps
        self._cars: dict[int, _CarTrace] = {}
        self._last_prune: float | None = None

    def reset(self) -> None:
        self._cars.clear()
        self._last_prune = None

    def progress(self, car: int) -> float | None:
        trace = self._cars.get(car)
        return trace.last_progress if trace else None

    def update(self, car: int, laps: int, spline: float, t: float) -> None:
        progress = float(laps) + min(max(float(spline), 0.0), 1.0)
        trace = self._cars.setdefault(car, _CarTrace())
        if trace.frozen:
            return
        last = trace.last_progress
        if last is not None:
            # The lap counter and spline wrap on slightly different updates near the line.
            if progress - last > 0.5 and spline > 0.9:
                progress -= 1.0
            elif last - progress > 0.5 and spline < 0.1:
                progress += 1.0
        if last is not None and progress < last - 0.05:
            # Teleport to the pits or a restart: start this car's trace again.
            trace.crossings.clear()
            last = None
        if last is not None and trace.last_time is not None and progress > last:
            first = int(last * self.buckets) + 1
            final = int(progress * self.buckets)
            span = progress - last
            for b in range(first, final + 1):
                if b not in trace.crossings:
                    frac = (b / self.buckets - last) / span
                    trace.crossings[b] = trace.last_time + frac * (t - trace.last_time)
        elif last is None:
            trace.crossings[int(progress * self.buckets)] = t
        if last is None or progress >= last:
            trace.last_progress = progress
            trace.last_time = t
        self._maybe_prune(t)

    def time_at(self, car: int, progress: float) -> float | None:
        trace = self._cars.get(car)
        if trace is None:
            return None
        pos = progress * self.buckets
        b0 = int(pos)
        t0 = trace.crossings.get(b0)
        t1 = trace.crossings.get(b0 + 1)
        if t0 is None:
            return None
        if t1 is None:
            return t0
        return t0 + (pos - b0) * (t1 - t0)

    def gap(self, car: int, ahead: int) -> float | None:
        """Seconds car ``car`` is behind car ``ahead``, or None if not known yet."""
        trace = self._cars.get(car)
        if trace is None or trace.last_progress is None or trace.last_time is None:
            return None
        passed = self.time_at(ahead, trace.last_progress)
        if passed is None:
            return None
        return max(0.0, trace.last_time - passed)

    def freeze(self, car: int, progress: float, t: float) -> None:
        """Stop tracking a car that took the flag; its gap stays the one at (progress, t)."""
        trace = self._cars.setdefault(car, _CarTrace())
        trace.last_progress = progress
        trace.last_time = t
        trace.frozen = True

    def is_frozen(self, car: int) -> bool:
        trace = self._cars.get(car)
        return bool(trace and trace.frozen)

    def drop(self, car: int) -> None:
        self._cars.pop(car, None)

    def _maybe_prune(self, t: float) -> None:
        if self._last_prune is not None and t - self._last_prune < 1.0:
            return
        self._last_prune = t
        progresses = [c.last_progress for c in self._cars.values() if c.last_progress is not None]
        if not progresses:
            return
        cutoff = int((min(progresses) - self.keep_laps) * self.buckets)
        for trace in self._cars.values():
            for b in [b for b in trace.crossings if b < cutoff]:
                del trace.crossings[b]


# --------------------------------------------------------------------------------------
# Lap validity
# --------------------------------------------------------------------------------------


class LapValidityLatch:
    """Remembers whether each lap of the player's car was invalidated.

    ``laps`` is the source's completed-lap count, so the lap in progress is ``laps + 1``.
    A lap is invalid once ``current_invalid`` was seen during it, or ``last_invalid`` after
    it. Once invalid it stays invalid. Keying by the source's own lap counter means another
    transport's lap counter may be a frame ahead or behind without mixing up laps.
    """

    def __init__(self) -> None:
        self._invalid: dict[int, bool] = {}

    def reset(self) -> None:
        self._invalid.clear()

    def update(self, car: CarSample) -> None:
        current = car.laps + 1
        self._invalid[current] = self._invalid.get(current, False) or car.current_invalid
        if car.laps > 0 and car.last_ms is not None:
            self._invalid[car.laps] = self._invalid.get(car.laps, False) or car.last_invalid

    def is_invalid(self, lap: int | None) -> bool | None:
        if lap is None:
            return None
        return self._invalid.get(lap)


# --------------------------------------------------------------------------------------
# Tracker
# --------------------------------------------------------------------------------------


@dataclass
class StandingsTracker:
    """Per-session state: gaps, the player's lap validity and the chequered-flag finish.

    Once the session is over the leader finishes at its next line crossing, and every other
    car at its first crossing after that. Each car's gap is frozen at its finish, so a
    post-race teleport to the pits does not scramble the classification gaps.
    """

    gaps: SplineGapTracker = field(default_factory=SplineGapTracker)
    validity: LapValidityLatch = field(default_factory=LapValidityLatch)
    car_seq: dict[int, int] = field(default_factory=dict)
    leader_finish_s: float | None = None
    # car -> (line, time) of its latest line crossing, so a leader whose crossing lands one
    # update before the source reports the session as over still finishes at that crossing.
    last_crossing: dict[int, tuple[float, float]] = field(default_factory=dict)

    LEADER_FINISH_GRACE_S = 2.0

    def reset(self) -> None:
        self.gaps.reset()
        self.validity.reset()
        self.car_seq.clear()
        self.leader_finish_s = None
        self.last_crossing.clear()

    def observe(self, car: CarSample, seq: int, ts: float, *, session_over: bool) -> None:
        """Feed one car's sample; ``seq`` identifies new data, so repeats are ignored."""
        if self.car_seq.get(car.car_index) == seq:
            return
        self.car_seq[car.car_index] = seq
        before = self.gaps.progress(car.car_index)
        self.gaps.update(car.car_index, car.laps, car.spline, ts)
        crossing = self._crossing(car.car_index, before, ts)
        if crossing is not None:
            self.last_crossing[car.car_index] = crossing
        if session_over:
            self._check_finish(car, crossing, ts)

    def prune(self, present: set[int]) -> None:
        for gone in set(self.car_seq) - present:
            self.car_seq.pop(gone, None)
            self.last_crossing.pop(gone, None)
            self.gaps.drop(gone)

    def _crossing(self, car: int, before: float | None, ts: float) -> tuple[float, float] | None:
        """(line, time) if this update took the car across the start/finish line."""
        after = self.gaps.progress(car)
        if self.gaps.is_frozen(car) or before is None or after is None or int(after) <= int(before):
            return None
        line = float(int(after))
        crossed = self.gaps.time_at(car, line)
        return line, (crossed if crossed is not None else ts)

    def _check_finish(self, car: CarSample, crossing: tuple[float, float] | None, ts: float) -> None:
        gaps = self.gaps
        if gaps.is_frozen(car.car_index):
            return
        if self.leader_finish_s is None:
            if car.position != 1:
                return
            if crossing is None:
                recent = self.last_crossing.get(car.car_index)
                progress = gaps.progress(car.car_index)
                if (
                    recent is None
                    or progress is None
                    or recent[0] != float(int(progress))
                    or ts - recent[1] > self.LEADER_FINISH_GRACE_S
                ):
                    return
                crossing = recent
            line, t = crossing
            self.leader_finish_s = t
            gaps.freeze(car.car_index, line, t)
        elif crossing is not None and crossing[1] >= self.leader_finish_s:
            gaps.freeze(car.car_index, *crossing)

    def entries(self, cars: dict[int, CarSample], track_m: float | None, is_race: bool) -> list[DriverStanding]:
        """Canonical entries ordered by position; race gaps from progress, else best-lap deltas."""
        ordered = sorted((c for c in cars.values() if c.position > 0), key=lambda c: c.position)
        leader = ordered[0] if ordered else None
        out: list[DriverStanding] = []
        prev: CarSample | None = None
        prev_gap: float | None = None
        for car in ordered:
            gap_leader: float | None
            gap_ahead: float | None
            if leader is None or car is leader:
                gap_leader, gap_ahead = (0.0, None) if car is leader else (None, None)
            elif is_race:
                gap_leader = self.gaps.gap(car.car_index, leader.car_index)
                gap_ahead = self.gaps.gap(car.car_index, prev.car_index) if prev is not None else None
                if gap_ahead is None and gap_leader is not None and prev_gap is not None:
                    gap_ahead = max(0.0, gap_leader - prev_gap)
            else:
                prev_best = prev.best_ms if prev is not None else None
                gap_leader = _delta_s(car.best_ms, leader.best_ms)
                gap_ahead = _delta_s(car.best_ms, prev_best)
            out.append(
                DriverStanding(
                    car_index=car.car_index,
                    driver_name=car.name,
                    position=car.position,
                    current_lap=car.laps + 1,
                    lap_distance_m=round(car.spline * track_m, 1) if track_m is not None else None,
                    last_lap_ms=car.last_ms,
                    best_lap_ms=car.best_ms,
                    gap_to_leader_s=round(gap_leader, 3) if gap_leader is not None else None,
                    gap_to_car_ahead_s=round(gap_ahead, 3) if gap_ahead is not None else None,
                    in_pits=car.in_pits,
                )
            )
            prev, prev_gap = car, gap_leader
        return out


def _delta_s(best: int | None, reference: int | None) -> float | None:
    return (best - reference) / 1000.0 if best is not None and reference is not None else None
