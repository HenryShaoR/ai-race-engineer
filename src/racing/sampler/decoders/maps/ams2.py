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

from dataclasses import dataclass, field
import hashlib
import logging
from typing import Any, Callable, Mapping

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
)
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.decoders.field_map import FieldMapDecoder, FieldSpec
from racing.sampler.decoders.maps.ams2_structs import (
    SEQUENCE_OFFSET,
    SHARED_MEMORY_SIZE,
    SHARED_MEMORY_VERSION,
    Ams2SharedMemory,
    parse,
)
from racing.sampler.decoders.maps.rf2_structs import cstr
from racing.sampler.decoders.standings import CarSample, LapValidityLatch, StandingsTracker

logger = logging.getLogger("racing.sampler.ams2")

CHANNEL = "data"
BLOCK_NAME = "$pcars2$"
CACHE_KEY = "ams2.sm"
FUEL_KG_PER_L = 0.75
KELVIN = 273.15
CORNERS = ("fl", "fr", "rl", "rr")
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
SESSION_FORMATION = 4
RACE_STATE_FINISHED, RACE_STATE_DISQUALIFIED = 3, 4
FLAG_BLACK_WHITE = 8
KPA_PER_PSI = 6.894757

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
FLAG_REASONS = {1: "solo_crash", 2: "vehicle_crash", 3: "vehicle_obstruction"}
YFS_RACE_HALT = 8
FCY_STATES = frozenset(range(1, 8))  # pending .. resume

PIT_MODES = {0: "none", 1: "driving_in", 2: "in_pit", 3: "driving_out", 4: "in_garage", 5: "out_of_garage"}
PIT_LANE_MODES = frozenset({1, 2, 3})
PIT_SCHEDULES = {0: "none", 1: "player_requested", 2: "engineer_requested", 3: "damage_requested",
                 4: "mandatory", 5: "drive_through", 6: "stop_go", 7: "pit_spot_occupied"}
SCHEDULE_DRIVE_THROUGH, SCHEDULE_STOP_GO = 5, 6
CAR_SPEED_LIMITER = 8
DRS_INSTALLED, DRS_AVAILABLE_NOW, DRS_ACTIVE = 1, 8, 16


def seconds_to_ms(value: float) -> int | None:
    v = float(value)
    return int(round(v * 1000.0)) if v > 0.0 and v == v else None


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


class _SessionTracker:
    """session_uid per (track, session state); a restart or falling lap count starts a new one."""

    def __init__(self) -> None:
        self.uid: str | None = None
        self._key: tuple[Any, ...] | None = None
        self._laps: int | None = None
        self._restarting = False

    def update(self, key: tuple[Any, ...], game_state: int, laps: int, ts: float) -> str:
        restarted = key == self._key and (
            (self._restarting and game_state != GAME_RESTARTING)
            or (self._laps is not None and laps < self._laps)
        )
        self._restarting = game_state == GAME_RESTARTING
        # The formation lap belongs to its race: keep one uid when it turns into the race.
        same_race = self._key is not None and key[:-1] == self._key[:-1] and {key[-1], self._key[-1]} == {4, 5}
        if self.uid is None or (key != self._key and not same_race) or restarted:
            raw = "|".join(str(k) for k in ("ams2", *key, f"{ts:.3f}"))
            self.uid = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        self._key = key
        self._laps = laps
        return self.uid


class _PenaltyTracker:
    """Player penalties from the pit schedule, the flag and the race state.

    Seen live (demo, track-limit tolerance 1): every cut shows the black-and-white flag (8) for
    3 s; the warning that exceeds the tolerance also sets the pit schedule to drive-through on the
    same tick; a later one disqualifies (race state 4, black flag) and clears the schedule while
    the car is on track. So: PENA warning on a new black-and-white flag, PENA penalty when the
    schedule becomes drive-through / stop-and-go, PENA disqualification on race state 4, and
    DTSV / SGSV only when the schedule clears in the pit lane.
    """

    def __init__(self) -> None:
        self._uid: str | None = None
        self._schedule: int | None = None
        self._pit_mode: int = 0
        self._flag: int = 0
        self._race_state: int = 0
        self._warnings: int = 0

    def events(self, sm: Ams2SharedMemory, uid: str, ts: float) -> list[NativeEvent]:
        schedule, pit_mode = int(sm.mPitSchedule), int(sm.mPitMode)
        flag, race_state = int(sm.mHighestFlagColour), int(sm.mRaceState)
        idx = player_index(sm)
        lap = int(sm.mParticipantInfo[idx].mCurrentLap) if idx is not None else None
        if uid != self._uid:
            self._uid, self._schedule, self._pit_mode = uid, schedule, pit_mode
            self._flag, self._race_state, self._warnings = flag, race_state, 0
            return []
        out: list[NativeEvent] = []
        penalty_kinds = (SCHEDULE_DRIVE_THROUGH, SCHEDULE_STOP_GO)
        new_warning = flag == FLAG_BLACK_WHITE and self._flag != FLAG_BLACK_WHITE
        if new_warning:
            self._warnings += 1
        if race_state == RACE_STATE_DISQUALIFIED and self._race_state != RACE_STATE_DISQUALIFIED:
            out.append(NativeEvent(code="PENA", timestamp_s=ts, payload={
                "penalty": "disqualified",
                "infringement": "unknown",
                "category": "disqualification",
                "summary": "Disqualified from the race",
                "warnings_this_session": self._warnings,
                "is_player": True,
                "lap": lap,
            }))
        elif schedule in penalty_kinds and schedule != self._schedule:
            drive_through = schedule == SCHEDULE_DRIVE_THROUGH
            kind = "Drive-through penalty" if drive_through else "Stop-and-go penalty"
            out.append(NativeEvent(code="PENA", timestamp_s=ts, payload={
                "penalty": "drive_through" if drive_through else "stop_go",
                "infringement": "repeated_warnings" if new_warning else "unknown",
                "category": "penalty",
                "summary": f"{kind} after repeated warnings" if new_warning else kind,
                "warnings_this_session": self._warnings,
                "is_player": True,
                "lap": lap,
            }))
        elif new_warning:
            out.append(NativeEvent(code="PENA", timestamp_s=ts, payload={
                "penalty": "warning",
                "infringement": "track_limits_or_driving_standards",
                "category": "warning",
                "summary": "Black-and-white flag: warning for cutting the track or driving standards",
                "warnings_this_session": self._warnings,
                "is_player": True,
                "lap": lap,
            }))
        if self._schedule in penalty_kinds and schedule not in penalty_kinds:
            if pit_mode in PIT_LANE_MODES or self._pit_mode in PIT_LANE_MODES:
                code = "DTSV" if self._schedule == SCHEDULE_DRIVE_THROUGH else "SGSV"
                out.append(NativeEvent(code=code, timestamp_s=ts, payload={"is_player": True}))
        self._schedule, self._pit_mode = schedule, pit_mode
        self._flag, self._race_state = flag, race_state
        return out


class Ams2Decoder(FieldMapDecoder):
    """Parses the block once per tick and gates it on game state and layout version."""

    def __init__(self, *, overrides: list[Callable[[Ams2SharedMemory, RawSnapshot, CanonicalFrame], None]],
                 event_fn: Callable[[Ams2SharedMemory, CanonicalFrame, float], list[NativeEvent]], **kwargs: Any) -> None:
        super().__init__(overrides=[self._wrap(fn) for fn in overrides], **kwargs)
        self._event_fn = event_fn
        self.sm: Ams2SharedMemory | None = None
        self._version_logged = False

    def _wrap(self, fn: Callable[[Ams2SharedMemory, RawSnapshot, CanonicalFrame], None]) -> Any:
        def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
            if self.sm is not None and CHANNEL in changed:
                fn(self.sm, raw, frame)
        return override

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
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
        self.sm = sm
        self._parsed_cache[CACHE_KEY] = sm
        snapshot = raw if sm is not None else RawSnapshot(timestamp_s=raw.timestamp_s, slots={}, events=raw.events)
        frame = super().decode(snapshot)
        if sm is not None and frame.session is not None:
            frame.native_events.extend(self._event_fn(sm, frame, raw.timestamp_s))
        return frame


Extractor = Callable[[bytes, Mapping[str, Any]], Any]


def sm_x(fn: Callable[[Ams2SharedMemory], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        sm = cache.get(CACHE_KEY)
        return fn(sm) if sm is not None else None
    return extract


def player_x(fn: Callable[[Any], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        sm = cache.get(CACHE_KEY)
        idx = player_index(sm) if sm is not None else None
        return fn(sm.mParticipantInfo[idx]) if idx is not None else None
    return extract


@dataclass
class _State:
    session: _SessionTracker = field(default_factory=_SessionTracker)
    standings: StandingsTracker = field(default_factory=StandingsTracker)
    validity: LapValidityLatch = field(default_factory=LapValidityLatch)
    penalties: _PenaltyTracker = field(default_factory=_PenaltyTracker)
    uid: str | None = None


@dataclass(frozen=True)
class Ams2Spec:
    game_id: str = "ams2"

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        return {CHANNEL: ShmBlockSpec(BLOCK_NAME, SHARED_MEMORY_SIZE, counter_offset=SEQUENCE_OFFSET,
                                      seqlock=True, missing_hint=MISSING_HINT)}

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
            "own_car.in_pits": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mPitMode) != 0)),
            "own_car.speed_kph": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mSpeed) * 3.6, 1)),
                                           min_val=0.0, max_val=500.0),
            "own_car.gear": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mGear)), min_val=-1, max_val=10),
            "own_car.rpm": FieldSpec(CHANNEL, sm_x(lambda s: int(s.mRpm)), min_val=0, max_val=25000),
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
            "fuel.fuel_in_tank_kg": FieldSpec(
                CHANNEL, sm_x(lambda s: round(float(s.mFuelLevel) * float(s.mFuelCapacity) * FUEL_KG_PER_L, 3)),
                min_val=0.0, max_val=300.0),
            "fuel.fuel_capacity_kg": FieldSpec(
                CHANNEL, sm_x(lambda s: round(float(s.mFuelCapacity) * FUEL_KG_PER_L, 3) or None), min_val=1.0, max_val=300.0),
            "tyres.compound": FieldSpec(CHANNEL, sm_x(lambda s: cstr(s.mTyreCompound[0]) or None)),
            "weather.air_temp_c": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mAmbientTemperature), 1)),
                                            min_val=-40.0, max_val=80.0),
            "weather.track_temp_c": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mTrackTemperature), 1)),
                                              min_val=-40.0, max_val=90.0),
            "weather.rain_pct": FieldSpec(CHANNEL, sm_x(lambda s: round(float(s.mRainDensity) * 100.0, 1)),
                                          min_val=0.0, max_val=100.0),
        }
        for i, c in enumerate(CORNERS):
            m[f"tyres.{c}.wear_pct"] = FieldSpec(  # 0 = new, rises (~0.5 %/lap live)
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mTyreWear[i]) * 100.0, 2)), min_val=0.0, max_val=100.0)
            m[f"tyres.{c}.surface_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: surface_temp_c(s, i)), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.inner_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mTyreCarcassTemp[i]) - KELVIN, 1)
                              if float(s.mTyreCarcassTemp[i]) > 1.0 else None), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.pressure_psi"] = FieldSpec(  # kPa live (180 = 1.80 bar in game), despite the header
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mAirPressure[i]) / KPA_PER_PSI, 2) or None),
                min_val=5.0, max_val=60.0)
            m[f"tyres.{c}.brake_temp_c"] = FieldSpec(
                CHANNEL, sm_x(lambda s, i=i: round(float(s.mBrakeTempCelsius[i]), 1) or None), min_val=-20.0, max_val=1500.0)
        return m

    # ------------------------------------------------------------------ overrides

    TIMING_FIELDS = (
        "own_car.last_lap_time_ms",
        "own_car.best_lap_time_ms",
        "own_car.sector1_time_ms",
        "own_car.sector2_time_ms",
        "own_car.current_lap_invalid",
        "own_car.last_lap_invalid",
    )

    def native_override_fields(self) -> tuple[str, ...]:
        return (*self.TIMING_FIELDS, "session.session_uid", "standings.player_car_index",
                "standings.entries", "flags.flag", "flags.safety_car")

    def resolve_flags(self, sm: Ams2SharedMemory) -> FlagsState:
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
        return FlagsState(flag=flag, safety_car=safety_car)

    def cars(self, sm: Ams2SharedMemory) -> dict[int, CarSample]:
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

    def build_overrides(self, state: _State) -> list[Callable[[Ams2SharedMemory, RawSnapshot, CanonicalFrame], None]]:
        game_id = self.game_id

        def override(sm: Ams2SharedMemory, raw: RawSnapshot, frame: CanonicalFrame) -> None:
            name = track_name(sm)
            idx = player_index(sm)
            if name is None:
                return
            laps = int(sm.mParticipantInfo[idx].mLapsCompleted) if idx is not None else 0
            uid = state.session.update((name, cstr(sm.mCarName), int(sm.mSessionState)),
                                       int(sm.mGameState), laps, raw.timestamp_s)
            if uid != state.uid:
                state.uid = uid
                state.standings.reset()
                state.validity.reset()
            if frame.session is None:
                frame.session = SessionState(game_id=game_id, session_uid=uid)
            frame.session.session_uid = uid
            frame.flags = self.resolve_flags(sm)

            slot = raw.slots[CHANNEL]
            cars = self.cars(sm)
            is_race = SESSION_TYPES.get(int(sm.mSessionState)) == SessionType.RACE
            session_over = is_race and (
                int(sm.mHighestFlagColour) == 11
                or any(int(sm.mRaceStates[i]) == RACE_STATE_FINISHED for i in cars)
            )
            for car in cars.values():
                state.standings.observe(car, slot.seq, slot.timestamp_s, session_over=session_over)
            state.standings.prune(set(cars))
            track_m = float(sm.mTrackLength) or None
            frame.standings = StandingsState(player_car_index=idx,
                                             entries=state.standings.entries(cars, track_m, is_race))

            own = frame.own_car or OwnCarState()
            frame.own_car = own
            own.last_lap_time_ms = seconds_to_ms(sm.mLastLapTime)
            own.best_lap_time_ms = seconds_to_ms(sm.mBestLapTime)
            own.sector1_time_ms = seconds_to_ms(sm.mCurrentSector1Time)
            own.sector2_time_ms = seconds_to_ms(sm.mCurrentSector2Time)
            if idx is not None and idx in cars:
                me = cars[idx]
                state.validity.update(CarSample(
                    car_index=idx, position=me.position, laps=me.laps, spline=me.spline,
                    last_ms=own.last_lap_time_ms, current_invalid=bool(sm.mLapInvalidated)))
                own.current_lap_invalid = state.validity.is_invalid(me.laps + 1)
                own.last_lap_invalid = state.validity.is_invalid(me.laps) if me.laps > 0 else None

            frame.extras.update(
                pit_mode=PIT_MODES.get(int(sm.mPitMode), str(int(sm.mPitMode))),
                pit_schedule=PIT_SCHEDULES.get(int(sm.mPitSchedule), str(int(sm.mPitSchedule))),
                flag_reason=FLAG_REASONS.get(int(sm.mHighestFlagReason)),
                yellow_flag_state=int(sm.mYellowFlagState),
                enforced_pit_stop_lap=int(sm.mEnforcedPitStopLap) if int(sm.mEnforcedPitStopLap) > 0 else None,
                split_ahead_s=round(float(sm.mSplitTimeAhead), 3) if float(sm.mSplitTimeAhead) >= 0 else None,
                split_behind_s=round(float(sm.mSplitTimeBehind), 3) if float(sm.mSplitTimeBehind) >= 0 else None,
                layout_version=int(sm.mVersion),
                build_version=int(sm.mBuildVersionNumber),
            )

        return [override]

    def build_decoder(self) -> Ams2Decoder:
        state = _State()

        def events(sm: Ams2SharedMemory, frame: CanonicalFrame, ts: float) -> list[NativeEvent]:
            uid = frame.session.session_uid if frame.session is not None else None
            return state.penalties.events(sm, uid, ts) if uid else []

        return Ams2Decoder(
            overrides=self.build_overrides(state),
            event_fn=events,
            game_id=self.game_id,
            field_map=self.build_field_map(),
            override_channels={"session": (CHANNEL,), "standings": (CHANNEL,), "flags": (CHANNEL,),
                               "own_car": (CHANNEL,)},
            native_override_fields=self.native_override_fields(),
        )


AMS2_SPEC = Ams2Spec()
