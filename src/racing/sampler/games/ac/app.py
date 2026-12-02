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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from racing.common.canonical import (
    CanonicalFrame,
    OwnCarState,
    SessionType,
    StandingsState,
)
from racing.common.units import cstr, lap_ms
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.decoders.components.lap_validity import LapValidity
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.decoders.standings import CarSample, StandingsTracker
from racing.sampler.games.ac.structs import (
    AC_APP_BLOCK_VERSION,
    AcAppBlock,
    parse_block,
)

logger = logging.getLogger("racing.sampler.ac_standings")

APP_CHANNEL = "cars"
STALE_APP_S = 5.0
AC_FLAG_CHEQUERED = 5

APP_NATIVE_FIELDS: tuple[str, ...] = (
    "standings.player_car_index",
    "standings.entries",
    "own_car.current_lap_invalid",
    "own_car.last_lap_invalid",
)
# AC's cut rule: a cut is more tyres off track than allowed (default allowance 2).
AC_TYRES_OUT_ALLOWED = 2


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
    for c, pos in zip(raw_cars, positions, strict=True):
        name = cstr(c.driverName) or None
        out[int(c.carId)] = CarSample(
            car_index=int(c.carId),
            position=pos + offset,
            laps=max(0, int(c.lapCount)),
            spline=float(c.spline),
            last_ms=lap_ms(c.lastLapMs),
            best_ms=lap_ms(c.bestLapMs),
            in_pits=bool(c.inPitline or c.inPit),
            name=name,
            current_invalid=bool(c.lapInvalid),
        )
    return out


class AcLapValidity(LapValidity):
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
        super().__init__()
        self.tyres_allowed = tyres_allowed
        self._laps: int | None = None
        self._best: int | None = None  # app BestLap as last seen
        self._best_before: int | None = None  # app BestLap before the latest lap completed

    def reset(self) -> None:
        super().reset()
        self._laps = self._best = self._best_before = None

    def update(self, *, laps: int, last_ms: int | None, best_ms: int | None, tyres_out: int | None,
               flagged: bool = False) -> None:
        if self._laps is not None and laps > self._laps:
            self._best_before = self._best
        self._laps = laps
        off = tyres_out is not None and tyres_out > self.tyres_allowed
        self.mark(laps + 1, off or flagged)
        if laps > 0 and last_ms:
            if best_ms == last_ms and best_ms != self._best_before:
                self.settle(laps, False)  # AC took it as its new best
            elif best_ms == last_ms:
                pass  # ties the previous best to the ms: cannot tell, keep the live verdict
            elif self._best_before is None or last_ms < self._best_before:
                self.settle(laps, True)  # would have been the best, AC refused it
        self._best = best_ms


@dataclass(frozen=True)
class _RacePhase:
    """Where the session stands, from AC's graphics block."""

    is_race: bool = False
    chequered: bool = False
    racing: bool = False  # a race, started and not yet chequered: the real-time order holds
    total_laps: int = 0

    @classmethod
    def of(cls, graphics: Any, session_types: Mapping[int, SessionType]) -> _RacePhase:
        if graphics is None:
            return cls()
        is_race = session_types.get(int(graphics.session)) == SessionType.RACE
        chequered = int(graphics.flag) == AC_FLAG_CHEQUERED
        # Real-time order is wrong for the first seconds of a race (Crew Chief waits 10 s too).
        started = int(graphics.completedLaps) > 0 or int(graphics.iCurrentTime) > 10_000
        return cls(is_race, chequered, is_race and not chequered and started, int(graphics.numberOfLaps))


class AppOverride(FrameOverride[Any]):
    """Standings and the player's lap validity from the AiRaceEngineer in-game app's block.

    Sets the standings freshness itself (the app's slot time), so a stopped app ages out.
    """

    channels = frozenset({APP_CHANNEL, "graphics", "physics"})
    provides = APP_NATIVE_FIELDS
    freshness: ClassVar[Mapping[str, tuple[str, ...]]] = {}

    def __init__(self, session_types: Mapping[int, SessionType]) -> None:
        self.session_types = session_types
        self.standings = StandingsTracker()
        self.own_validity = AcLapValidity()
        self.session_uid: str | None = None
        self.version_logged = False

    def apply(self, view: Any, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        read = self._read_block(raw)
        if read is None:
            return
        slot, block = read
        self._observe_session(frame)
        phase = _RacePhase.of(view.graphics, self.session_types)
        cars = app_cars(block, use_realtime=phase.racing)
        if not cars:
            return
        player = 0 if 0 in cars else (int(block.focusedCar) if int(block.focusedCar) in cars else None)
        self._publish_standings(frame, slot, cars, phase, player)
        self._update_own_car(view, frame, block, cars, player)

    def _read_block(self, raw: RawSnapshot) -> tuple[RawSlot, Any] | None:
        """The app's block while it is fresh and of the version this code reads."""
        slot = raw.slots.get(APP_CHANNEL)
        if slot is None:
            return None
        if raw.timestamp_s - slot.timestamp_s > STALE_APP_S:
            return None  # AC (or the app) stopped: keep the last standings, which age out
        block = parse_block(AcAppBlock, slot.data)
        if int(block.version) == AC_APP_BLOCK_VERSION:
            return slot, block
        if not self.version_logged:
            self.version_logged = True
            logger.warning(
                "AiRaceEngineer AC app block version %s, expected %s: reinstall the app "
                "(python -m racing.devtools.install_ac_app)",
                int(block.version),
                AC_APP_BLOCK_VERSION,
            )
        return None

    def _observe_session(self, frame: CanonicalFrame) -> None:
        uid = frame.session.session_uid if frame.session is not None else None
        if uid != self.session_uid:
            self.session_uid = uid
            self.standings.reset()
            self.own_validity.reset()

    def _publish_standings(
        self, frame: CanonicalFrame, slot: RawSlot, cars: dict[int, CarSample], phase: _RacePhase, player: int | None
    ) -> None:
        leader_laps = max(c.laps for c in cars.values())
        session_over = phase.is_race and (
            phase.chequered or (phase.total_laps > 0 and leader_laps >= phase.total_laps)
        )
        for car in cars.values():
            self.standings.observe(car, slot.seq, slot.timestamp_s, session_over=session_over)
        self.standings.prune(set(cars))
        track_m = frame.session.track_length_m if frame.session is not None else None
        frame.standings = StandingsState(
            player_car_index=player, entries=self.standings.entries(cars, track_m, phase.is_race)
        )
        frame.freshness["standings"] = max(frame.freshness.get("standings", 0.0), slot.timestamp_s)

    def _update_own_car(
        self, view: Any, frame: CanonicalFrame, block: Any, cars: dict[int, CarSample], player: int | None
    ) -> None:
        """The player's position from the live order, and lap validity from the app's lap data."""
        own = frame.own_car = frame.own_car or OwnCarState()
        if player is not None:
            me = block.cars[next(i for i in range(int(block.numCars)) if int(block.cars[i].carId) == player)]
            physics = view.physics
            self.own_validity.update(
                laps=max(0, int(me.lapCount)),
                last_ms=lap_ms(me.lastLapMs),
                best_ms=lap_ms(me.bestLapMs),
                tyres_out=int(physics.numberOfTyresOut) if physics is not None else None,
                flagged=bool(me.lapInvalid),
            )
            if cars[player].position > 0:
                own.position = cars[player].position
        self.own_validity.fill(own, own.current_lap)
