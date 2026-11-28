"""AC: other cars from the AiRaceEngineer in-game app (shared-memory channel ``cars``).

AC's own shared memory describes only the player's car. Our app
(integrations/assettocorsa/apps/python/AiRaceEngineer) copies every car from AC's Python API
into ``Local\\acpmf_airaceengineer``. Single source per concept:
- other cars (entries, names, pit state, gaps) come from the app block only;
- the player is car 0 (AC lists the player first), falling back to the focused car;
- own timing, flags and track length stay on AC's native blocks;
- own lap validity: see ``AcLapValidity`` (AC's LapInvalidated never changes);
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
    "own_car.last_lap_invalid",
)
# AC's cut rule: a cut is more tyres off track than allowed (default allowance 2).
AC_TYRES_OUT_ALLOWED = 2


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


class AcLapValidity:
    """The player's lap validity in AC.

    AC's ``acsys.CS.LapInvalidated`` stayed 0 in recordings where the game showed "cut
    detected" (hotlap and race), so two other signals are combined:

    - live: the lap in progress is invalid once more than ``tyres_allowed`` tyres were off
      track (shared-memory physics.numberOfTyresOut; AC's own cut rule, as Crew Chief uses);
    - at the line: AC's Python BestLap only takes valid laps. A completed lap that AC took as
      its best is valid; one faster than the previous best (or the first timed lap) that AC did
      not take is invalid. Slower laps keep the live verdict.

    Laps are keyed by the app's lap counter (lap in progress = completed laps + 1).
    """

    def __init__(self, tyres_allowed: int = AC_TYRES_OUT_ALLOWED) -> None:
        self.tyres_allowed = tyres_allowed
        self._invalid: dict[int, bool] = {}
        self._laps: int | None = None
        self._best: int | None = None  # app BestLap as last seen
        self._best_before: int | None = None  # app BestLap before the latest lap completed

    def reset(self) -> None:
        self.__init__(self.tyres_allowed)

    def update(self, *, laps: int, last_ms: int | None, best_ms: int | None, tyres_out: int | None,
               flagged: bool = False) -> None:
        if self._laps is not None and laps > self._laps:
            self._best_before = self._best
        self._laps = laps
        current = laps + 1
        off = tyres_out is not None and tyres_out > self.tyres_allowed
        self._invalid[current] = self._invalid.get(current, False) or off or flagged
        if laps > 0 and last_ms:
            if best_ms == last_ms and best_ms != self._best_before:
                self._invalid[laps] = False  # AC took it as its new best
            elif best_ms == last_ms:
                pass  # ties the previous best to the ms: cannot tell, keep the live verdict
            elif self._best_before is None or last_ms < self._best_before:
                self._invalid[laps] = True  # would have been the best, AC refused it
        self._best = best_ms

    def is_invalid(self, lap: int | None) -> bool | None:
        return None if lap is None else self._invalid.get(lap)


class AppState(StandingsTracker):
    def __init__(self) -> None:
        super().__init__()
        self.session_uid: str | None = None
        self.version_logged = False
        self.own_validity = AcLapValidity()


def build_app_override(
    *,
    graphics_struct: type,
    physics_struct: type | None = None,
    session_types: Mapping[int, SessionType],
    state: AppState | None = None,
) -> Callable[[RawSnapshot, CanonicalFrame, set[str]], None]:
    """FieldMapDecoder override that fills standings and own lap validity from the app block."""
    st = state or AppState()

    def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
        slot = raw.slots.get(APP_CHANNEL)
        if slot is None or not ({APP_CHANNEL, "graphics", "physics"} & changed):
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
            st.own_validity.reset()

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
            me = block.cars[next(i for i in range(int(block.numCars)) if int(block.cars[i].carId) == player)]
            p_slot = raw.slots.get("physics")
            tyres_out = (
                int(parse_block(physics_struct, p_slot.data).numberOfTyresOut)
                if physics_struct is not None and p_slot is not None
                else None
            )
            st.own_validity.update(
                laps=max(0, int(me.lapCount)),
                last_ms=_lap_ms(me.lastLapMs),
                best_ms=_lap_ms(me.bestLapMs),
                tyres_out=tyres_out,
                flagged=bool(me.lapInvalid),
            )
            if cars[player].position > 0:
                own.position = cars[player].position
        lap = own.current_lap
        own.current_lap_invalid = st.own_validity.is_invalid(lap)
        own.last_lap_invalid = st.own_validity.is_invalid(lap - 1) if lap is not None and lap > 1 else None

    return override
