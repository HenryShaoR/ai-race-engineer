"""Automobilista 2 decoder (shared memory, Project CARS 2 layout v14, channel ``data``).

Built from the header layout and its documented units; live-only details are marked
"verify live" until a probe confirms them (the demo ships no header).

- One block with a seqlock (``mSequenceNumber`` odd while writing): ``ShmBuffer`` handles it.
- Data is only trusted while ``mGameState`` is playing, paused or in a menu with time
  ticking; front end, replay and exited states hold stale data.
- Only layout version 14 is decoded; another version logs once and decodes nothing, since
  every offset after the first changed fields would be wrong.
- Player: ``mViewedParticipantIndex`` (the car being driven or watched).
- Other cars: positions, laps, lap distance, last/best laps, invalid laps, pit modes. AMS2
  gives no per-car gaps (only the player's split times), so standings gaps come from
  ``StandingsTracker``'s progress-based timing, as for AC.
- Penalties: ``mPitSchedule`` says drive-through (5) or stop-and-go (6), unlike rF2/LMU.
- No per-sector flags; the player's highest flag plus ``mYellowFlagState`` (full course).
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    NativeEvent,
    OwnCarState,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
    combine_compounds,
)
from racing.common.events.penalties import PenaltyCategory, PenaltyKind
from racing.common.units import (
    CORNERS,
    cstr,
    kelvin_to_c,
    kpa_to_psi,
    litres_to_kg,
    mps_to_kph,
    seconds_to_ms,
)
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.buffers.shm_consistency import Seqlock
from racing.sampler.decoders.components.lap_validity import LapValidityLatch
from racing.sampler.decoders.components.penalties import PenaltyTracker, penalty_issued, penalty_served
from racing.sampler.decoders.components.session_uid import SessionUidTracker
from racing.sampler.decoders.field_map import ExtractorFn, FieldMapDecoder, FieldSpec, view_field
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.decoders.standings import (
    CarSample,
    StandingsTracker,
)
from racing.sampler.game_spec import ShmGameSpec
from racing.sampler.games.ams2.structs import (
    SEQUENCE_OFFSET,
    SHARED_MEMORY_SIZE,
    SHARED_MEMORY_VERSION,
    Ams2SharedMemory,
    parse,
)

logger = logging.getLogger("racing.sampler.ams2")

CHANNEL = "data"
BLOCK_NAME = "$pcars2$"
MISSING_HINT = (
    "$pcars2$ not found: in AMS2 set Options > System > Shared Memory to 'Project CARS 2' "
    "and apply (game updates can reset it; docs/setup/automobilista-2.md)"
)

GAME_PLAYING, GAME_PAUSED, GAME_MENU_TICKING, GAME_RESTARTING = 2, 3, 4, 5
LIVE_GAME_STATES = frozenset({GAME_PLAYING, GAME_PAUSED, GAME_MENU_TICKING})

SESSION_TYPES: Mapping[int, SessionType] = {
    1: SessionType.PRACTICE,
    2: SessionType.PRACTICE,  # test
    3: SessionType.QUALIFYING,
    4: SessionType.RACE,  # formation lap
    5: SessionType.RACE,
    6: SessionType.PRACTICE,  # time attack
}
SESSION_FORMATION, SESSION_RACE = 4, 5
RACE_STATE_FINISHED, RACE_STATE_DISQUALIFIED = 3, 4
FLAG_CHEQUERED = 11
FLAG_BLACK_WHITE = 8

FLAGS: Mapping[int, FlagType] = {
    1: FlagType.GREEN,
    2: FlagType.BLUE,
    3: FlagType.NONE,  # white, slow car ahead: not announced (as in ACC)
    4: FlagType.WHITE,  # white, final lap
    5: FlagType.RED,
    6: FlagType.YELLOW,
    7: FlagType.DOUBLE_YELLOW,
    8: FlagType.PENALTY,  # black and white: unsportsmanlike warning
    9: FlagType.ORANGE,  # black with orange circle: damage, pit now
    10: FlagType.BLACK,
    11: FlagType.CHEQUERED,
}
YFS_RACE_HALT = 8
FCY_STATES = frozenset(range(1, 8))  # pending .. resume
FCY_ENDING_STATES = frozenset({6, 7})  # last lap, resume: the safety car comes in this lap

PIT_LANE_MODES = frozenset({1, 2, 3})
SCHEDULE_DRIVE_THROUGH, SCHEDULE_STOP_GO = 5, 6
CAR_SPEED_LIMITER = 8
DRS_INSTALLED, DRS_AVAILABLE_NOW, DRS_ACTIVE = 1, 8, 16


def track_name(sm: Ams2SharedMemory) -> str | None:
    location = cstr(sm.mTranslatedTrackLocation) or cstr(sm.mTrackLocation)
    variation = cstr(sm.mTranslatedTrackVariation) or cstr(sm.mTrackVariation)
    name = " ".join(p for p in (location, variation) if p)
    return name or None


def session_time_left_s(sm: Ams2SharedMemory) -> float | None:
    """mEventTimeRemaining is in seconds live (the header says ms); -1 in a lap race."""
    if float(sm.mSessionDuration) <= 0.0:
        return None
    value = float(sm.mEventTimeRemaining)
    return round(value, 1) if value >= 0.0 else None


def player_index(sm: Ams2SharedMemory) -> int | None:
    idx = int(sm.mViewedParticipantIndex)
    count = max(0, min(int(sm.mNumParticipants), len(sm.mParticipantInfo)))
    return idx if 0 <= idx < count else None


def canonical_sector(raw: int) -> int | None:
    """mCurrentSector counts from 0 (0, 1, 2 live; -1 unset)."""
    v = int(raw)
    return v + 1 if 0 <= v <= 2 else None


def _avg_c(*values: float) -> float | None:
    vals = [float(v) for v in values if float(v) != 0.0]
    return round(sum(vals) / len(vals), 1) if vals else None


def surface_temp_c(sm: Ams2SharedMemory, i: int) -> float | None:
    across = _avg_c(sm.mTyreTempLeft[i], sm.mTyreTempCenter[i], sm.mTyreTempRight[i])
    return across if across is not None else _avg_c(sm.mTyreTemp[i])


def _pct(fraction: float) -> float:
    """A 0-1 damage value as a percentage."""
    return round(float(fraction) * 100.0, 1)


_PCT = dict(min_val=0.0, max_val=100.0)


class _SessionTracker(SessionUidTracker[tuple[int, int]]):
    """Key (track, car, session state); progress ``(game_state, laps)``.

    A restart is the game leaving its restarting state or the lap count falling. The
    formation lap belongs to its race, so formation -> race keeps the uid.
    """

    _restarting = False
    _laps: int | None = None

    def is_restart(self, progress: tuple[int, int]) -> bool:
        game_state, laps = progress
        return (self._restarting and game_state != GAME_RESTARTING) or (self._laps is not None and laps < self._laps)

    def continues(self, old: tuple, new: tuple) -> bool:
        return old[:-1] == new[:-1] and {old[-1], new[-1]} == {SESSION_FORMATION, SESSION_RACE}

    def observe(self, progress: tuple[int, int]) -> None:
        game_state, self._laps = progress
        self._restarting = game_state == GAME_RESTARTING


@dataclass(frozen=True)
class _PenaltyState:
    schedule: int
    pit_mode: int
    flag: int
    race_state: int
    lap: int | None

    @classmethod
    def of(cls, sm: Ams2SharedMemory) -> _PenaltyState:
        idx = player_index(sm)
        return cls(
            schedule=int(sm.mPitSchedule),
            pit_mode=int(sm.mPitMode),
            flag=int(sm.mHighestFlagColour),
            race_state=int(sm.mRaceState),
            lap=int(sm.mParticipantInfo[idx].mCurrentLap) if idx is not None else None,
        )


_PENALTY_SCHEDULES = (SCHEDULE_DRIVE_THROUGH, SCHEDULE_STOP_GO)


class Ams2PenaltyTracker(PenaltyTracker[_PenaltyState]):
    """Player penalties from the pit schedule, the flag and the race state.

    Seen live (demo, track-limit tolerance 1): every cut shows the black-and-white flag (8) for
    3 s; the warning that exceeds the tolerance also sets the pit schedule to drive-through on the
    same tick; a later one disqualifies (race state 4, black flag) and clears the schedule while
    the car is on track. So: a warning on a new black-and-white flag, a penalty when the schedule
    becomes drive-through / stop-and-go, a disqualification on race state 4, and served only when
    the schedule clears in the pit lane.
    """

    def __init__(self) -> None:
        super().__init__()
        self._warnings = 0

    def on_new_session(self) -> None:
        self._warnings = 0

    def diff(self, prev: _PenaltyState, curr: _PenaltyState, ts: float) -> list[NativeEvent]:
        out: list[NativeEvent] = []
        new_warning = curr.flag == FLAG_BLACK_WHITE and prev.flag != FLAG_BLACK_WHITE
        if new_warning:
            self._warnings += 1
        common = {"lap": curr.lap, "warnings_this_session": self._warnings}
        if curr.race_state == RACE_STATE_DISQUALIFIED and prev.race_state != RACE_STATE_DISQUALIFIED:
            out.append(penalty_issued(ts, penalty=PenaltyKind.DISQUALIFIED, infringement="unknown",
                                      category=PenaltyCategory.DISQUALIFICATION,
                                      summary="Disqualified from the race", **common))
        elif curr.schedule in _PENALTY_SCHEDULES and curr.schedule != prev.schedule:
            drive_through = curr.schedule == SCHEDULE_DRIVE_THROUGH
            kind = "Drive-through penalty" if drive_through else "Stop-and-go penalty"
            out.append(penalty_issued(
                ts,
                penalty=PenaltyKind.DRIVE_THROUGH if drive_through else PenaltyKind.STOP_GO,
                infringement="repeated_warnings" if new_warning else "unknown",
                category=PenaltyCategory.PENALTY,
                summary=f"{kind} after repeated warnings" if new_warning else kind,
                **common,
            ))
        elif new_warning:
            out.append(penalty_issued(
                ts,
                penalty=PenaltyKind.WARNING,
                infringement="track_limits_or_driving_standards",
                category=PenaltyCategory.WARNING,
                summary="Black-and-white flag: warning for cutting the track or driving standards",
                **common,
            ))
        in_pit_lane = curr.pit_mode in PIT_LANE_MODES or prev.pit_mode in PIT_LANE_MODES
        if prev.schedule in _PENALTY_SCHEDULES and curr.schedule not in _PENALTY_SCHEDULES and in_pit_lane:
            out.append(penalty_served(ts, drive_through=prev.schedule == SCHEDULE_DRIVE_THROUGH))
        return out


@dataclass
class Ams2View:
    """One tick's parsed block, with the player and the active cars resolved once."""

    sm: Ams2SharedMemory
    track: str | None
    player_index: int | None

    @property
    def player(self) -> Any:
        return self.sm.mParticipantInfo[self.player_index] if self.player_index is not None else None

    @functools.cached_property
    def cars(self) -> dict[int, CarSample]:
        sm = self.sm
        track_m = float(sm.mTrackLength)
        count = max(0, min(int(sm.mNumParticipants), len(sm.mParticipantInfo)))
        out: dict[int, CarSample] = {}
        for i in range(count):
            p = sm.mParticipantInfo[i]
            if not p.mIsActive:
                continue
            spline = float(p.mCurrentLapDistance) / track_m if track_m > 0 else 0.0
            out[i] = CarSample(
                car_index=i,
                position=int(p.mRacePosition),
                laps=int(p.mLapsCompleted),
                spline=min(max(spline, 0.0), 1.0),
                last_ms=seconds_to_ms(sm.mLastLapTimes[i]),
                best_ms=seconds_to_ms(sm.mFastestLapTimes[i]),
                in_pits=int(sm.mPitModes[i]) != 0,
                name=cstr(p.mName) or None,
                current_invalid=bool(sm.mLapsInvalidated[i]),
            )
        return out

    @property
    def is_race(self) -> bool:
        return SESSION_TYPES.get(int(self.sm.mSessionState)) == SessionType.RACE


def sm_x(fn: Callable[[Ams2SharedMemory], Any]) -> ExtractorFn:
    return view_field(lambda v: fn(v.sm))


def player_x(fn: Callable[[Any], Any]) -> ExtractorFn:
    return view_field(lambda v: fn(v.player) if v.player is not None else None)


def resolve_flags(sm: Ams2SharedMemory) -> FlagsState:
    yfs = int(sm.mYellowFlagState)
    flag = FLAGS.get(int(sm.mHighestFlagColour), FlagType.NONE)
    if yfs == YFS_RACE_HALT:
        flag = FlagType.RED
    elif yfs in FCY_STATES and flag not in (FlagType.RED, FlagType.CHEQUERED, FlagType.BLACK):
        flag = FlagType.YELLOW
    safety_car = SafetyCarStatus.NONE
    if yfs in FCY_STATES:
        safety_car = SafetyCarStatus.FULL
    elif int(sm.mSessionState) == SESSION_FORMATION:
        safety_car = SafetyCarStatus.FORMATION
    return FlagsState(flag=flag, safety_car=safety_car, safety_car_ending=yfs in FCY_ENDING_STATES)


# ---------------------------------------------------------------------- overrides


@dataclass
class _State:
    """Per-session state shared by the overrides; reset when the session uid changes."""

    session: _SessionTracker = field(default_factory=lambda: _SessionTracker("ams2"))
    standings: StandingsTracker = field(default_factory=StandingsTracker)
    validity: LapValidityLatch = field(default_factory=LapValidityLatch)
    uid: str | None = None


class _Ams2Override(FrameOverride[Ams2View]):
    channels = frozenset({CHANNEL})

    def __init__(self, state: _State) -> None:
        self.state = state

    def applies(self, view: Ams2View) -> bool:
        return view.track is not None  # nothing session-related before the track is loaded


class SessionOverride(_Ams2Override):
    provides = ("session.session_uid",)

    def apply(self, view: Ams2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        sm, state = view.sm, self.state
        laps = int(view.player.mLapsCompleted) if view.player is not None else 0
        uid = state.session.update((view.track, cstr(sm.mCarName), int(sm.mSessionState)),
                                   (int(sm.mGameState), laps), raw.timestamp_s)
        if uid != state.uid:
            state.uid = uid
            state.standings.reset()
            state.validity.reset()
        if frame.session is None:
            frame.session = SessionState(game_id="ams2", session_uid=uid)
        frame.session.session_uid = uid


class FlagsOverride(_Ams2Override):
    provides = ("flags.flag", "flags.safety_car", "flags.safety_car_ending")

    def apply(self, view: Ams2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        frame.flags = resolve_flags(view.sm)


class StandingsOverride(_Ams2Override):
    provides = ("standings.player_car_index", "standings.entries")

    def apply(self, view: Ams2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        sm, tracker, cars = view.sm, self.state.standings, view.cars
        slot = raw.slots[CHANNEL]
        session_over = view.is_race and (
            int(sm.mHighestFlagColour) == FLAG_CHEQUERED
            or any(int(sm.mRaceStates[i]) == RACE_STATE_FINISHED for i in cars)
        )
        for car in cars.values():
            tracker.observe(car, slot.seq, slot.timestamp_s, session_over=session_over)
        tracker.prune(set(cars))
        track_m = float(sm.mTrackLength) or None
        frame.standings = StandingsState(player_car_index=view.player_index,
                                         entries=tracker.entries(cars, track_m, view.is_race))


class TimingOverride(_Ams2Override):
    """Own lap and sector times (they must be able to become None) and latched lap validity."""

    provides = (
        "own_car.last_lap_time_ms",
        "own_car.best_lap_time_ms",
        "own_car.sector1_time_ms",
        "own_car.sector2_time_ms",
        "own_car.current_lap_invalid",
        "own_car.last_lap_invalid",
    )

    def apply(self, view: Ams2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        sm, validity = view.sm, self.state.validity
        own = frame.own_car or OwnCarState()
        frame.own_car = own
        own.last_lap_time_ms = seconds_to_ms(sm.mLastLapTime)
        own.best_lap_time_ms = seconds_to_ms(sm.mBestLapTime)
        own.sector1_time_ms = seconds_to_ms(sm.mCurrentSector1Time)
        own.sector2_time_ms = seconds_to_ms(sm.mCurrentSector2Time)
        me = view.cars.get(view.player_index) if view.player_index is not None else None
        if me is not None:
            validity.update(CarSample(car_index=me.car_index, position=me.position, laps=me.laps, spline=me.spline,
                                      last_ms=own.last_lap_time_ms, current_invalid=bool(sm.mLapInvalidated)))
            validity.fill(own, me.laps + 1)


class Ams2Decoder(FieldMapDecoder):
    """Gates the block on layout version and game state and parses it once per tick."""

    def __init__(self, **kwargs: Any) -> None:
        state = _State()
        overrides = [SessionOverride(state), FlagsOverride(state), StandingsOverride(state), TimingOverride(state)]
        super().__init__(overrides=overrides, **kwargs)
        self._penalties = Ams2PenaltyTracker()
        self._version_logged = False

    def prepare(self, raw: RawSnapshot) -> tuple[RawSnapshot, Ams2View | None]:
        slot = raw.slots.get(CHANNEL)
        sm = parse(slot.data) if slot is not None else None
        if sm is not None and int(sm.mVersion) != SHARED_MEMORY_VERSION:
            if not self._version_logged:
                self._version_logged = True
                logger.error("AMS2 shared memory version %d, expected %d: data not decoded (update "
                             "AiRaceEngineer or check the game's Support/SharedMemory header)",
                             int(sm.mVersion), SHARED_MEMORY_VERSION)
            sm = None
        if sm is not None and (int(sm.mGameState) not in LIVE_GAME_STATES or int(sm.mSessionState) == 0):
            # Session state 0 (invalid) flickers in while paused on the way back to the menus.
            sm = None
        if sm is None:
            return RawSnapshot(timestamp_s=raw.timestamp_s, slots={}, events=raw.events), None
        return raw, Ams2View(sm=sm, track=track_name(sm), player_index=player_index(sm))

    def derive_events(self, view: Ams2View, frame: CanonicalFrame) -> list[NativeEvent]:
        uid = frame.session.session_uid if frame.session is not None else None
        return self._penalties.events(uid, _PenaltyState.of(view.sm), frame.timestamp_s) if uid else []


@dataclass(frozen=True)
class Ams2Spec(ShmGameSpec):
    game_id: str = "ams2"
    process_names: ClassVar[tuple[str, ...]] = ("ams2avx.exe", "ams2.exe", "ams2demoavx.exe", "ams2demo.exe")

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        return {CHANNEL: ShmBlockSpec(BLOCK_NAME, SHARED_MEMORY_SIZE, Seqlock(offset=SEQUENCE_OFFSET),
                                      missing_hint=MISSING_HINT)}

    def build_field_map(self) -> dict[str, FieldSpec]:
        game_id = self.game_id
        m: dict[str, FieldSpec] = {
            "session.game_id": FieldSpec(CHANNEL, lambda _p, _c: game_id),
            "session.session_type": FieldSpec(
                CHANNEL, sm_x(lambda s: SESSION_TYPES.get(int(s.mSessionState), SessionType.UNKNOWN))),
            "session.track_name": FieldSpec(CHANNEL, sm_x(track_name)),
            "session.total_laps": FieldSpec(
                CHANNEL, sm_x(lambda s: int(s.mLapsInEvent) if float(s.mSessionDuration) <= 0.0 else None),
                min_val=1, max_val=1000),
            "session.session_time_left_s": FieldSpec(CHANNEL, sm_x(session_time_left_s), min_val=0.0),
            "session.additional_laps": FieldSpec(
                CHANNEL, sm_x(lambda s: int(s.mSessionAdditionalLaps) if float(s.mSessionDuration) > 0.0 else None),
                min_val=0, max_val=100),
            "session.track_length_m": FieldSpec(
                CHANNEL, sm_x(lambda s: round(float(s.mTrackLength), 1)), min_val=100.0, max_val=30000.0),
            "own_car.position": FieldSpec(CHANNEL, player_x(lambda p: int(p.mRacePosition)), min_val=1, max_val=64),
            "own_car.current_lap": FieldSpec(
                CHANNEL, player_x(lambda p: int(p.mLapsCompleted) + 1), min_val=1, max_val=1000),
            "own_car.current_lap_time_ms": FieldSpec(CHANNEL, sm_x(lambda s: seconds_to_ms(s.mCurrentTime)), min_val=0),
            "own_car.sector": FieldSpec(CHANNEL, player_x(lambda p: canonical_sector(p.mCurrentSector))),
            "own_car.lap_distance_m": FieldSpec(
                CHANNEL, player_x(lambda p: round(float(p.mCurrentLapDistance), 1)), min_val=0.0),
            "own_car.world_x": FieldSpec(CHANNEL, player_x(lambda p: round(float(p.mWorldPosition[0]), 1))),
            "own_car.world_z": FieldSpec(CHANNEL, player_x(lambda p: round(float(p.mWorldPosition[2]), 1))),
            "own_car.in_pits": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mPitMode) != 0)),
            "own_car.speed_kph": FieldSpec(CHANNEL, sm_x(lambda s: round(mps_to_kph(float(s.mSpeed)), 1)),
                                           min_val=0.0, max_val=500.0),
            "own_car.gear": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mGear)), min_val=-1, max_val=10),
            "own_car.rpm": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mRpm)), min_val=0, max_val=25000),
            "own_car.throttle_pct": FieldSpec(CHANNEL, sm_x(lambda s: s.mThrottle), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.brake_pct": FieldSpec(CHANNEL, sm_x(lambda s: s.mBrake), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.steer_pct": FieldSpec(CHANNEL, sm_x(lambda s: s.mSteering), transform=lambda v: round(float(v) * 100.0, 1), min_val=-100.0, max_val=100.0),
            "own_car.pit_limiter": FieldSpec(CHANNEL, sm_x(lambda s: bool(int(s.mCarFlags) & CAR_SPEED_LIMITER))),
            "own_car.brake_bias_pct": FieldSpec(
                # mBrakeBias is the rear share: 0.45 live with 55 % front shown in game.
                CHANNEL, sm_x(lambda s: round((1.0 - float(s.mBrakeBias)) * 100.0, 1)
                              if 0.0 < float(s.mBrakeBias) < 1.0 else None),
                min_val=1.0, max_val=99.0),
            "own_car.tc_level": FieldSpec(
                CHANNEL, sm_x(lambda s: int(s.mTractionControlSetting) if int(s.mTractionControlSetting) >= 0 else None),
                min_val=0, max_val=50),
            "own_car.abs_level": FieldSpec(
                CHANNEL, sm_x(lambda s: int(s.mAntiLockSetting) if int(s.mAntiLockSetting) >= 0 else None),
                min_val=0, max_val=50),
            "own_car.drs_allowed": FieldSpec(
                CHANNEL, sm_x(lambda s: bool(int(s.mDrsState) & DRS_AVAILABLE_NOW) if int(s.mDrsState) & DRS_INSTALLED else None)),
            "own_car.drs_active": FieldSpec(
                CHANNEL, sm_x(lambda s: bool(int(s.mDrsState) & DRS_ACTIVE) if int(s.mDrsState) & DRS_INSTALLED else None)),
            "own_car.aero_damage_pct": FieldSpec(CHANNEL, sm_x(lambda s: _pct(s.mAeroDamage)), **_PCT),
            "own_car.engine_damage_pct": FieldSpec(CHANNEL, sm_x(lambda s: _pct(s.mEngineDamage)), **_PCT),
            "own_car.suspension_damage_pct": FieldSpec(
                CHANNEL, sm_x(lambda s: _pct(max(s.mSuspensionDamage))), **_PCT),
            "fuel.fuel_in_tank_kg": FieldSpec(
                CHANNEL, sm_x(lambda s: litres_to_kg(float(s.mFuelLevel) * float(s.mFuelCapacity))),
                min_val=0.0, max_val=300.0),
            "fuel.fuel_capacity_kg": FieldSpec(
                CHANNEL, sm_x(lambda s: litres_to_kg(s.mFuelCapacity) or None), min_val=1.0, max_val=300.0),
            "tyres.compound": FieldSpec(
                CHANNEL, sm_x(lambda s: combine_compounds(*(cstr(s.mTyreCompound[i]) or None for i in range(4))))),
            "weather.air_temp_c": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mAmbientTemperature), 1)),
                                            min_val=-40.0, max_val=80.0),
            "weather.track_temp_c": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mTrackTemperature), 1)),
                                              min_val=-40.0, max_val=90.0),
            "weather.rain_pct": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mRainDensity) * 100.0, 1)),
                                          min_val=0.0, max_val=100.0),
        }
        for i, c in enumerate(CORNERS):
            m[f"tyres.{c}.compound"] = FieldSpec(CHANNEL, sm_x(lambda s, i=i: cstr(s.mTyreCompound[i]) or None))
            m[f"tyres.{c}.wear_pct"] = FieldSpec(  # 0 = new, rises (~0.5 %/lap live)
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mTyreWear[i]) * 100.0, 2)), min_val=0.0, max_val=100.0)
            m[f"tyres.{c}.surface_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: surface_temp_c(s, i)), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.inner_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: kelvin_to_c(s.mTyreCarcassTemp[i])), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.pressure_psi"] = FieldSpec(  # kPa live (180 = 1.80 bar in game), despite the header
                CHANNEL, sm_x(lambda s, i=i: kpa_to_psi(s.mAirPressure[i]) or None),
                min_val=5.0, max_val=60.0)
            m[f"tyres.{c}.brake_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mBrakeTempCelsius[i]), 1) or None), min_val=-20.0, max_val=1500.0)
        return m

    def build_decoder(self) -> Ams2Decoder:
        return Ams2Decoder(game_id=self.game_id, field_map=self.build_field_map())


AMS2_SPEC = Ams2Spec()
