"""ACC broadcasting (UDP) -> canonical standings, gaps, own-car lap validity and track length.

Single source per concept, as the plan requires:
- every other car (standings entries, gaps) comes from the broadcasting API only;
- the player's car index comes from shared memory (graphics.playerCarID), falling back to
  the broadcast focused car;
- own lap completion stays on shared memory; the broadcast only supplies whether that lap
  was invalidated (``LapValidityLatch``), keyed by the broadcast lap counter so the two
  transports' clocks may be a frame apart;
- track length comes from TRACK_DATA (shared memory reports 0 in ACC).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Callable

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    OwnCarState,
    StandingsState,
)
from racing.sampler.buffers.acc_broadcast import (
    CAR_CHANNEL_PREFIX,
    ENTRY_CHANNEL_PREFIX,
    ENTRY_LIST_CHANNEL,
    REALTIME_CHANNEL,
    TRACK_CHANNEL,
)
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.maps.acc_broadcast import (
    BroadcastParseError,
    CarUpdate,
    EntryList,
    EntryListCar,
    RealtimeUpdate,
    TrackData,
    parse_message,
)

logger = logging.getLogger("racing.sampler.acc_standings")

ACC_RACE_SESSION_TYPE = 10
ACC_PHASE_SESSION_OVER = 6  # race clock or laps done: cars take the flag from here
STALE_CAR_S = 5.0

BROADCAST_NATIVE_FIELDS: tuple[str, ...] = (
    "standings.player_car_index",
    "standings.entries",
    "own_car.current_lap_invalid",
    "own_car.lap_distance_m",
    "session.track_length_m",
)


def _parse(data: bytes, expected: type) -> Any | None:
    try:
        msg = parse_message(data)
    except BroadcastParseError:
        return None
    return msg if isinstance(msg, expected) else None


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

    ``laps`` is the broadcast completed-lap count, so the lap in progress is ``laps + 1``.
    A lap is invalid once CurrentLap.isInvalid was seen during it, or LastLap.isInvalid
    after it. Once invalid it stays invalid.
    """

    def __init__(self) -> None:
        self._invalid: dict[int, bool] = {}

    def reset(self) -> None:
        self._invalid.clear()

    def update(self, car: CarUpdate) -> None:
        current = car.laps + 1
        self._invalid[current] = self._invalid.get(current, False) or car.current_lap.is_invalid
        if car.laps > 0 and car.last_lap.lap_time_ms is not None:
            self._invalid[car.laps] = self._invalid.get(car.laps, False) or car.last_lap.is_invalid

    def is_invalid(self, lap: int | None) -> bool | None:
        if lap is None:
            return None
        return self._invalid.get(lap)


# --------------------------------------------------------------------------------------
# Override
# --------------------------------------------------------------------------------------


@dataclass
class BroadcastState:
    gaps: SplineGapTracker = field(default_factory=SplineGapTracker)
    validity: LapValidityLatch = field(default_factory=LapValidityLatch)
    session_key: tuple[int, int] | None = None
    car_seq: dict[int, int] = field(default_factory=dict)
    # Once the session is over the leader finishes at its next line crossing, and every other
    # car at its first crossing after that. Each car's gap is frozen at its finish, so the
    # post-race teleport to the pits does not scramble the classification gaps.
    leader_finish_s: float | None = None


PlayerCarFn = Callable[[RawSnapshot], int | None]


def build_broadcast_override(
    player_car_index: PlayerCarFn,
    state: BroadcastState | None = None,
) -> Callable[[RawSnapshot, CanonicalFrame, set[str]], None]:
    """Return a FieldMapDecoder override that fills the broadcast-sourced fields."""
    st = state or BroadcastState()

    def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
        udp_changed = any(ch.startswith("udp.") for ch in changed)
        if not udp_changed and "graphics" not in changed:
            return

        realtime_slot = raw.slots.get(REALTIME_CHANNEL)
        realtime = _parse(realtime_slot.data, RealtimeUpdate) if realtime_slot else None
        if realtime is not None:
            key = (realtime.session_index, realtime.session_type)
            if key != st.session_key:
                if st.session_key is not None:
                    logger.info("ACC broadcast session changed %s -> %s; resetting gaps", st.session_key, key)
                st.session_key = key
                st.gaps.reset()
                st.validity.reset()
                st.car_seq.clear()
                st.leader_finish_s = None

        track_slot = raw.slots.get(TRACK_CHANNEL)
        track = _parse(track_slot.data, TrackData) if track_slot else None
        track_m = float(track.track_meters) if track is not None and track.track_meters > 0 else None

        entry_list_slot = raw.slots.get(ENTRY_LIST_CHANNEL)
        entry_list = _parse(entry_list_slot.data, EntryList) if entry_list_slot else None
        allowed = set(entry_list.car_indices) if entry_list is not None else None

        session_over = realtime is not None and realtime.phase >= ACC_PHASE_SESSION_OVER
        cars: dict[int, CarUpdate] = {}
        newest: float | None = None
        for channel, slot in raw.slots.items():
            if not channel.startswith(CAR_CHANNEL_PREFIX):
                continue
            if raw.timestamp_s - slot.timestamp_s > STALE_CAR_S:
                continue
            car = _parse(slot.data, CarUpdate)
            if car is None or (allowed is not None and car.car_index not in allowed):
                continue
            cars[car.car_index] = car
            newest = slot.timestamp_s if newest is None else max(newest, slot.timestamp_s)
            if st.car_seq.get(car.car_index) != slot.seq:
                st.car_seq[car.car_index] = slot.seq
                before = st.gaps.progress(car.car_index)
                st.gaps.update(car.car_index, car.laps, car.spline_position, slot.timestamp_s)
                if session_over:
                    _check_finish(st, car, before, slot.timestamp_s)

        for gone in set(st.car_seq) - set(cars):
            st.car_seq.pop(gone, None)
            st.gaps.drop(gone)

        player = player_car_index(raw)
        if (player is None or player not in cars) and realtime is not None:
            player = realtime.focused_car_index if realtime.focused_car_index in cars else player

        if track_m is not None and frame.session is not None:
            frame.session.track_length_m = track_m

        if not cars:
            return

        is_race = realtime is not None and realtime.session_type == ACC_RACE_SESSION_TYPE
        entries = _build_entries(raw, cars, track_m, st.gaps, is_race)
        frame.standings = StandingsState(player_car_index=player, entries=entries)
        if newest is not None:
            frame.freshness["standings"] = max(frame.freshness.get("standings", 0.0), newest)

        own = frame.own_car or OwnCarState()
        frame.own_car = own
        player_car = cars.get(player) if player is not None else None
        if player_car is not None:
            st.validity.update(player_car)
            if track_m is not None:
                own.lap_distance_m = round(player_car.spline_position * track_m, 1)
        own.current_lap_invalid = st.validity.is_invalid(own.current_lap)

    return override


def _check_finish(st: BroadcastState, car: CarUpdate, before: float | None, ts: float) -> None:
    """Freeze a car at the line when it takes the chequered flag."""
    gaps = st.gaps
    after = gaps.progress(car.car_index)
    if gaps.is_frozen(car.car_index) or before is None or after is None or int(after) <= int(before):
        return
    line = float(int(after))
    crossed = gaps.time_at(car.car_index, line)
    t = crossed if crossed is not None else ts
    if st.leader_finish_s is None:
        if car.position == 1:
            st.leader_finish_s = t
            gaps.freeze(car.car_index, line, t)
    elif t >= st.leader_finish_s:
        gaps.freeze(car.car_index, line, t)


def _build_entries(
    raw: RawSnapshot,
    cars: dict[int, CarUpdate],
    track_m: float | None,
    gaps: SplineGapTracker,
    is_race: bool,
) -> list[DriverStanding]:
    ordered = sorted((c for c in cars.values() if c.position > 0), key=lambda c: c.position)
    leader = ordered[0] if ordered else None
    entries: list[DriverStanding] = []
    prev: CarUpdate | None = None
    prev_gap: float | None = None
    for car in ordered:
        entry_slot = raw.slots.get(f"{ENTRY_CHANNEL_PREFIX}{car.car_index}")
        entry = _parse(entry_slot.data, EntryListCar) if entry_slot else None
        driver = entry.current_driver if entry is not None else None
        best = car.best_session_lap.lap_time_ms

        gap_leader: float | None
        gap_ahead: float | None
        if leader is None or car is leader:
            gap_leader, gap_ahead = (0.0, None) if car is leader else (None, None)
        elif is_race:
            gap_leader = gaps.gap(car.car_index, leader.car_index)
            gap_ahead = gaps.gap(car.car_index, prev.car_index) if prev is not None else None
            if gap_ahead is None and gap_leader is not None and prev_gap is not None:
                gap_ahead = max(0.0, gap_leader - prev_gap)
        else:
            # Practice / qualifying: gaps are best-lap deltas.
            leader_best = leader.best_session_lap.lap_time_ms
            prev_best = prev.best_session_lap.lap_time_ms if prev is not None else None
            gap_leader = (best - leader_best) / 1000.0 if best is not None and leader_best is not None else None
            gap_ahead = (best - prev_best) / 1000.0 if best is not None and prev_best is not None else None

        entries.append(
            DriverStanding(
                car_index=car.car_index,
                driver_name=driver.display_name if driver is not None else None,
                position=car.position,
                current_lap=car.laps + 1,
                lap_distance_m=round(car.spline_position * track_m, 1) if track_m is not None else None,
                last_lap_ms=car.last_lap.lap_time_ms,
                best_lap_ms=best,
                gap_to_leader_s=round(gap_leader, 3) if gap_leader is not None else None,
                gap_to_car_ahead_s=round(gap_ahead, 3) if gap_ahead is not None else None,
                in_pits=car.in_pits,
            )
        )
        prev, prev_gap = car, gap_leader
    return entries
