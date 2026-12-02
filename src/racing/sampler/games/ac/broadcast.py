"""ACC broadcasting (UDP) -> canonical standings, gaps, own-car lap validity and track length.

Single source per concept, as the plan requires:
- every other car (standings entries, gaps) comes from the broadcasting API only;
- the player's car index comes from shared memory (graphics.playerCarID), falling back to
  the broadcast focused car;
- own lap completion stays on shared memory; the broadcast only supplies whether that lap
  was invalidated (``LapValidityLatch``), keyed by the broadcast lap counter so the two
  transports' clocks may be a frame apart;
- track length comes from TRACK_DATA (shared memory reports 0 in ACC).

The game-agnostic parts (gaps, finish freeze, validity latch, entries) live in
``racing.sampler.decoders.standings``; this module adapts broadcast messages to them.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar

from racing.common.canonical import CanonicalFrame, OwnCarState, StandingsState
from racing.sampler.buffers.acc_broadcast import (
    CAR_CHANNEL_PREFIX,
    ENTRY_CHANNEL_PREFIX,
    ENTRY_LIST_CHANNEL,
    REALTIME_CHANNEL,
    TRACK_CHANNEL,
)
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.decoders.standings import (
    CarSample,
    SplineGapTracker,
    StandingsTracker,
)
from racing.sampler.protocols.acc_broadcast import (
    BroadcastParseError,
    CarUpdate,
    EntryList,
    EntryListCar,
    RealtimeUpdate,
    TrackData,
    parse_message,
)

__all__ = [
    "BROADCAST_NATIVE_FIELDS",
    "BroadcastOverride",
    "SplineGapTracker",
    "car_sample",
]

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


def car_sample(car: CarUpdate, entry: EntryListCar | None = None) -> CarSample:
    """Broadcast car update (plus its entry-list car, for the name) -> CarSample."""
    driver = entry.current_driver if entry is not None else None
    return CarSample(
        car_index=car.car_index,
        position=car.position,
        laps=car.laps,
        spline=car.spline_position,
        last_ms=car.last_lap.lap_time_ms,
        best_ms=car.best_session_lap.lap_time_ms,
        in_pits=car.in_pits,
        name=driver.display_name if driver is not None else None,
        current_invalid=car.current_lap.is_invalid,
        last_invalid=car.last_lap.is_invalid,
    )


class BroadcastOverride(FrameOverride[Any]):
    """Fills the broadcast-sourced fields (see the module docstring).

    Runs on any ``udp.*`` update and on graphics updates (the player's car index), and sets
    the standings freshness itself from the newest car update.
    """

    channels = frozenset({"graphics"})
    provides = BROADCAST_NATIVE_FIELDS
    freshness: ClassVar[Mapping[str, tuple[str, ...]]] = {}

    def __init__(self) -> None:
        self.standings = StandingsTracker()
        self.session_key: tuple[int, int] | None = None
        self.session_uid: str | None = None

    def triggered_by(self, changed: set[str]) -> bool:
        return "graphics" in changed or any(ch.startswith("udp.") for ch in changed)

    def _follow_session(self, realtime: RealtimeUpdate | None, uid: str | None) -> None:
        """Reset gaps and validity on a new session: the broadcast's session changed, or the frame's
        session uid did (a restart keeps the broadcast's session index; shared memory sees it)."""
        changed: list[str] = []
        if realtime is not None:
            key = (realtime.session_index, realtime.session_type)
            if key != self.session_key:
                if self.session_key is not None:
                    changed.append(f"broadcast session {self.session_key} -> {key}")
                self.session_key = key
        if uid is not None and uid != self.session_uid:
            if self.session_uid is not None:
                changed.append(f"session uid {self.session_uid} -> {uid}")
            self.session_uid = uid
        if changed:
            logger.info("ACC %s; resetting gaps", ", ".join(changed))
            self.standings.reset()

    def _observe_cars(self, raw: RawSnapshot, *, session_over: bool) -> tuple[dict[int, CarSample], float | None]:
        """Fresh car updates of the entry list's cars, fed to the tracker; and the newest update time."""
        entry_list_slot = raw.slots.get(ENTRY_LIST_CHANNEL)
        entry_list = _parse(entry_list_slot.data, EntryList) if entry_list_slot else None
        allowed = set(entry_list.car_indices) if entry_list is not None else None
        cars: dict[int, CarSample] = {}
        newest: float | None = None
        for channel, slot in raw.slots.items():
            if not channel.startswith(CAR_CHANNEL_PREFIX) or raw.timestamp_s - slot.timestamp_s > STALE_CAR_S:
                continue
            update = _parse(slot.data, CarUpdate)
            if update is None or (allowed is not None and update.car_index not in allowed):
                continue
            entry_slot = raw.slots.get(f"{ENTRY_CHANNEL_PREFIX}{update.car_index}")
            entry = _parse(entry_slot.data, EntryListCar) if entry_slot else None
            car = car_sample(update, entry)
            cars[car.car_index] = car
            newest = slot.timestamp_s if newest is None else max(newest, slot.timestamp_s)
            self.standings.observe(car, slot.seq, slot.timestamp_s, session_over=session_over)
        self.standings.prune(set(cars))
        return cars, newest

    @staticmethod
    def _player(view: Any, realtime: RealtimeUpdate | None, cars: dict[int, CarSample]) -> int | None:
        """The player's car comes from shared memory, else the broadcast's focused car."""
        player = int(view.graphics.playerCarID) if view.graphics is not None else None
        if (player is None or player not in cars) and realtime is not None:
            player = realtime.focused_car_index if realtime.focused_car_index in cars else player
        return player

    def apply(self, view: Any, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        st = self.standings
        realtime_slot = raw.slots.get(REALTIME_CHANNEL)
        realtime = _parse(realtime_slot.data, RealtimeUpdate) if realtime_slot else None
        self._follow_session(realtime, frame.session.session_uid if frame.session is not None else None)

        track_slot = raw.slots.get(TRACK_CHANNEL)
        track = _parse(track_slot.data, TrackData) if track_slot else None
        track_m = float(track.track_meters) if track is not None and track.track_meters > 0 else None

        session_over = realtime is not None and realtime.phase >= ACC_PHASE_SESSION_OVER
        cars, newest = self._observe_cars(raw, session_over=session_over)
        player = self._player(view, realtime, cars)

        if track_m is not None and frame.session is not None:
            frame.session.track_length_m = track_m

        if not cars:
            return

        is_race = realtime is not None and realtime.session_type == ACC_RACE_SESSION_TYPE
        frame.standings = StandingsState(player_car_index=player, entries=st.entries(cars, track_m, is_race))
        if newest is not None:
            frame.freshness["standings"] = max(frame.freshness.get("standings", 0.0), newest)

        own = frame.own_car = frame.own_car or OwnCarState()
        player_car = cars.get(player) if player is not None else None
        if player_car is not None:
            st.validity.update(player_car)
            if track_m is not None:
                own.lap_distance_m = round(player_car.spline * track_m, 1)
        st.validity.fill(own, own.current_lap, last_lap=False)
