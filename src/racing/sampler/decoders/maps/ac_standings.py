"""AC: other cars from the AiRaceEngineer in-game app (shared-memory channel ``cars``).

AC's own shared memory describes only the player's car. Our app
(integrations/assettocorsa/apps/python/AiRaceEngineer) copies every car from AC's Python API
into ``Local\\acpmf_airaceengineer``. Single source per concept:
- other cars (entries, names, pit state, gaps) come from the app block only;
- the player is car 0 (AC lists the player first), falling back to the focused car;
- own timing, flags and track length stay on AC's native blocks; the app adds whether the
  player's current lap was invalidated (latched by the app's lap counter);
- the player's position comes from the app while it runs: AC's native graphics.position only
  changes at the start/finish line (a recorded race showed P11 for all of lap 1 while the live
  order had the car 6th to 10th), and the leaderboard and position callouts must agree.

Positions: AC's real-time leaderboard can be 0-based and is unreliable right at the start
and after the chequered flag (Crew Chief notes the same), so a 0 anywhere shifts the board
by one, and outside the racing part of a race the classified leaderboard is used instead.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping

from racing.common.canonical import CanonicalFrame, OwnCarState, SessionType, StandingsState
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.maps.ac_structs import (
    AC_APP_BLOCK_VERSION,
    AcAppBlock,
    cstr,
    parse_block,
)
from racing.sampler.decoders.standings import CarSample, StandingsTracker

logger = logging.getLogger("racing.sampler.ac_standings")

APP_CHANNEL = "cars"
STALE_APP_S = 5.0
AC_FLAG_CHEQUERED = 5
INT32_MAX = 2147483647

APP_NATIVE_FIELDS: tuple[str, ...] = (
    "standings.player_car_index",
    "standings.entries",
    "own_car.current_lap_invalid",
)


def _lap_ms(value: int) -> int | None:
    v = int(value)
    return v if 0 < v < INT32_MAX else None


def _base(values: list[int]) -> int:
    """+1 for a 0-based board (any 0 present), else 0."""
    return 1 if values and min(values) == 0 else 0


def app_cars(block: Any, *, use_realtime: bool) -> dict[int, CarSample]:
    """Connected cars of an app block as CarSamples with 1-based positions."""
    raw_cars = [block.cars[i] for i in range(max(0, min(int(block.numCars), len(block.cars))))]
    raw_cars = [c for c in raw_cars if c.connected]
    realtime = [int(c.realtimePos) for c in raw_cars]
    board = [int(c.leaderboardPos) for c in raw_cars]
    # The real-time board is only trusted when it ranks every car uniquely.
    realtime_ok = use_realtime and len(set(realtime)) == len(realtime) and min(realtime, default=-1) >= 0
    positions = realtime if realtime_ok else board
    offset = _base(positions)
    out: dict[int, CarSample] = {}
    for c, pos in zip(raw_cars, positions):
        name = cstr(c.driverName) or None
        out[int(c.carId)] = CarSample(
            car_index=int(c.carId),
            position=pos + offset,
            laps=max(0, int(c.lapCount)),
            spline=float(c.spline),
            last_ms=_lap_ms(c.lastLapMs),
            best_ms=_lap_ms(c.bestLapMs),
            in_pits=bool(c.inPitline or c.inPit),
            name=name,
            current_invalid=bool(c.lapInvalid),
        )
    return out


class AppState(StandingsTracker):
    def __init__(self) -> None:
        super().__init__()
        self.session_uid: str | None = None
        self.version_logged = False


def build_app_override(
    *,
    graphics_struct: type,
    session_types: Mapping[int, SessionType],
    state: AppState | None = None,
) -> Callable[[RawSnapshot, CanonicalFrame, set[str]], None]:
    """FieldMapDecoder override that fills standings and own lap validity from the app block."""
    st = state or AppState()

    def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
        slot = raw.slots.get(APP_CHANNEL)
        if slot is None or not ({APP_CHANNEL, "graphics"} & changed):
            return
        if raw.timestamp_s - slot.timestamp_s > STALE_APP_S:
            return  # AC (or the app) stopped: keep the last standings, which age out
        block = parse_block(AcAppBlock, slot.data)
        if int(block.version) != AC_APP_BLOCK_VERSION:
            if not st.version_logged:
                st.version_logged = True
                logger.warning(
                    "AiRaceEngineer AC app block version %s, expected %s: reinstall the app "
                    "(python -m racing.devtools.install_ac_app)",
                    int(block.version),
                    AC_APP_BLOCK_VERSION,
                )
            return

        uid = frame.session.session_uid if frame.session is not None else None
        if uid != st.session_uid:
            st.session_uid = uid
            st.reset()

        g_slot = raw.slots.get("graphics")
        g = parse_block(graphics_struct, g_slot.data) if g_slot is not None else None
        is_race = g is not None and session_types.get(int(g.session)) == SessionType.RACE
        chequered = g is not None and int(g.flag) == AC_FLAG_CHEQUERED
        # Real-time order is wrong for the first seconds of a race (Crew Chief waits 10 s too).
        started = g is not None and (int(g.completedLaps) > 0 or int(g.iCurrentTime) > 10_000)
        racing = is_race and not chequered and started

        cars = app_cars(block, use_realtime=racing)
        if not cars:
            return
        total_laps = int(g.numberOfLaps) if g is not None else 0
        leader_laps = max(c.laps for c in cars.values())
        session_over = is_race and (chequered or (total_laps > 0 and leader_laps >= total_laps))
        for car in cars.values():
            st.observe(car, slot.seq, slot.timestamp_s, session_over=session_over)
        st.prune(set(cars))

        player = 0 if 0 in cars else (int(block.focusedCar) if int(block.focusedCar) in cars else None)
        track_m = frame.session.track_length_m if frame.session is not None else None
        frame.standings = StandingsState(player_car_index=player, entries=st.entries(cars, track_m, is_race))
        frame.freshness["standings"] = max(frame.freshness.get("standings", 0.0), slot.timestamp_s)

        own = frame.own_car or OwnCarState()
        frame.own_car = own
        if player is not None:
            st.validity.update(cars[player])
            if cars[player].position > 0:
                own.position = cars[player].position
        own.current_lap_invalid = st.validity.is_invalid(own.current_lap)

    return override
