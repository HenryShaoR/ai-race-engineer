"""rFactor 2 family decoder (rF2 via the shared-memory plugin; extended by lmu.py).

Both games publish the same InternalsPlugin data, so one decoder works on two logical
channels: ``scoring`` (session, every car's timing, flags; about 5 Hz) and ``telemetry``
(every car's physics; about 50 Hz). rF2 maps them to the plugin's ``$rFactor2SMMP_Scoring$``
and ``$rFactor2SMMP_Telemetry$`` blocks; LMU's built-in export holds both in ``LMU_Data``.

Findings from live probes (see the Phase 5 plan for the full notes):
- telemetry and scoring are separate arrays in different orders: join on ``mID``;
- the player is the scoring entry with ``mIsPlayer``;
- ``mSector``: 0 = sector 3, 1 = sector 1, 2 = sector 2;
- ``mSectorFlag``: 11 clear, 1 local yellow (index 0 = sector 1); [2, 2, 2] after the finish;
- ``mGamePhase``: 0 before session, 2-4 grid/formation/countdown, 5 green, 6 full-course
  yellow, 7 stopped, 8 over, 9 paused/loading. A restart goes 8 -> 0 and the clock resets;
- ``mCountLapFlag``: 2 lap and time count, 1 the lap time will not count. It can drop and
  recover mid-lap while the game still times the lap, so it is read live, not latched; the
  verdict on a completed lap is ``mLastLapTime`` (-1 when the lap was not timed);
- laps can complete in the pit lane;
- temperatures in Kelvin (0 while the car is in the garage), pressures in kPa, wear 1.0 new;
- native gaps (``mTimeBehindLeader`` / ``mTimeBehindNext``), so no spline gap tracking.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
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
    MS_PER_S,
    cstr,
    kelvin_to_c,
    kpa_to_psi,
    litres_to_kg,
    mps_to_kph,
    seconds_to_ms,
)
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.buffers.shm_consistency import VersionBlock
from racing.sampler.decoders.components.penalties import PenaltyTracker, penalty_issued, penalty_served
from racing.sampler.decoders.components.session_uid import SessionUidTracker
from racing.sampler.decoders.field_map import ExtractorFn, FieldMapDecoder, FieldSpec, view_field
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import ShmGameSpec
from racing.sampler.games.rf2.structs import (
    RF2_PLUGIN_LAYOUT,
    Rf2Layout,
    Rf2View,
    parse_view,
)

SCORING, TELEMETRY = "scoring", "telemetry"

PHASE_FORMATION, PHASE_COUNTDOWN, PHASE_GREEN = 3, 4, 5
PHASE_FCY, PHASE_STOPPED, PHASE_OVER = 6, 7, 8
SECTOR_YELLOW = 1
FLAG_BLUE = 6
COUNT_LAP_NOT_TIME, COUNT_LAP_AND_TIME = 1, 2
# mYellowFlagState 1-6: pending, pits closed, pit lead lap, pits open, last lap, resume.
FCY_STATES = frozenset(range(1, 7))
FCY_ENDING_STATES = frozenset({5, 6})  # last lap, resume: the safety car comes in this lap

# Plugin header semantics, confirmed in rF2 (garage exit 4, drive-through 2, stop 3).
RF2_PIT_STATES: Mapping[int, str] = {0: "none", 1: "request", 2: "entering", 3: "stopped", 4: "exiting"}

RF2_BLOCK_NAMES = {
    TELEMETRY: "$rFactor2SMMP_Telemetry$",
    SCORING: "$rFactor2SMMP_Scoring$",
}
RF2_MISSING_HINT = (
    "rF2 Shared Memory Map Plugin not loaded: install it with racing-install-rf2-plugin "
    "(docs/setup/rfactor2.md), then restart rFactor 2"
)


def session_type_for(session: int) -> SessionType:
    if 1 <= session <= 4 or session in (0, 9):  # practice, test day, warm-up
        return SessionType.PRACTICE
    if 5 <= session <= 8:
        return SessionType.QUALIFYING
    if 10 <= session <= 13:
        return SessionType.RACE
    return SessionType.UNKNOWN


def canonical_sector(raw: int) -> int | None:
    return {0: 3, 1: 1, 2: 2}.get(int(raw))


class _SessionTracker(SessionUidTracker[float]):
    """Key (track, session); a clock (mCurrentET) going back more than 2 s is a restart."""

    _last_et: float | None = None

    def is_restart(self, et: float) -> bool:
        return self._last_et is not None and et < self._last_et - 2.0

    def observe(self, et: float) -> None:
        self._last_et = et


@dataclass(frozen=True)
class _PenaltyState:
    count: int
    stopped: bool
    lap: int
    track_limits: tuple[float, float | None] | None


class Rf2PenaltyTracker(PenaltyTracker[_PenaltyState]):
    """Native penalty events from the player's penalty count (and LMU's track-limit points).

    rF2 and LMU only say how many penalties are outstanding, not which kind, so:
    - a count that rises is a penalty (kind unknown, never a time penalty);
    - a count that falls is served: a stop-and-go if the car was stopped in its box on this or the
      previous update (rF2 clears a stop-and-go when the car stops), else a drive-through (LMU
      cleared one at the pit exit);
    - each new track-limit penalty step (LMU) is a warning.
    """

    def __init__(self, stopped_states: frozenset[int]) -> None:
        super().__init__()
        self.stopped_states = stopped_states

    def state(self, view: Rf2View, track_limits: tuple[float, float | None] | None) -> _PenaltyState | None:
        player = view.player
        if player is None:
            return None
        return _PenaltyState(
            count=int(player.mNumPenalties),
            stopped=int(player.mPitState) in self.stopped_states,
            lap=int(player.mTotalLaps) + 1,
            track_limits=track_limits,
        )

    def diff(self, prev: _PenaltyState, curr: _PenaltyState, ts: float) -> list[NativeEvent]:
        out: list[NativeEvent] = []
        if curr.count > prev.count:
            out.append(penalty_issued(
                ts,
                penalty=PenaltyKind.PENDING_PENALTY,
                infringement="unknown",
                category=PenaltyCategory.PENALTY,
                summary=(
                    "Penalty to serve in the pit lane (the game does not say whether it is a "
                    "drive-through or a stop-and-go)"
                ),
                lap=curr.lap,
                pending_penalties=curr.count,
            ))
        elif curr.count < prev.count:
            # Cleared while stopped: a stop-and-go, or (LMU) a time penalty served during the
            # stop; the game does not say which. Cleared on the move: a drive-through.
            if curr.stopped or prev.stopped:
                out.append(penalty_served(ts, drive_through=False, penalty=PenaltyKind.SERVED_WHILE_STOPPED,
                                          pending_penalties=curr.count, inferred_from="pit_state"))
            else:
                out.append(penalty_served(ts, drive_through=True, pending_penalties=curr.count,
                                          inferred_from="pit_state"))
        # Every step counts (LMU shows 0.25 points per step to the driver): seen live, a cut
        # kept for ~4 s without giving the advantage back added one step.
        if curr.track_limits is not None and prev.track_limits is not None:
            total, per_penalty = curr.track_limits
            if total > prev.track_limits[0]:
                limit = f"; a penalty follows at {per_penalty:g} points" if per_penalty else ""
                out.append(penalty_issued(
                    ts,
                    penalty=PenaltyKind.TRACK_LIMITS_WARNING,
                    infringement="track_limits",
                    category=PenaltyCategory.WARNING,
                    summary=f"Track limits: {total:g} penalty points{limit}",
                    lap=curr.lap,
                    track_limits_points=total,
                ))
        return out


def info_x(fn: Callable[[Any], Any]) -> ExtractorFn:
    return view_field(lambda v: fn(v.info))


def player_x(fn: Callable[[Any], Any]) -> ExtractorFn:
    return view_field(lambda v: fn(v.player) if v.player is not None else None)


def view_x(fn: Callable[[Rf2View], Any]) -> ExtractorFn:
    """Extractor over the whole view, for fields that need the player."""
    return view_field(lambda v: fn(v) if v.player is not None else None)


def telem_x(fn: Callable[[Any], Any]) -> ExtractorFn:
    return view_field(lambda v: fn(v.player_telemetry) if v.player_telemetry is not None else None)


# LMU wheel mCompoundType: the compound's kind. mCompoundIndex is its place in the car's own list,
# which the front and rear name fields name (seen in a recorded race on Soft/Medium/Hard/Wet corners).
LMU_COMPOUND_TYPES: Mapping[int, str] = {0: "Soft", 1: "Medium", 2: "Hard", 3: "Wet"}


def tyre_compounds(tel: Any, per_wheel: bool) -> tuple[str | None, str | None, str | None, str | None]:
    """Each corner's compound (FL, FR, RL, RR): per axle from the name fields, or per wheel in LMU,
    where one tyre can be changed on its own."""
    front, rear = cstr(tel.mFrontTireCompoundName) or None, cstr(tel.mRearTireCompoundName) or None
    if not per_wheel:
        return front, front, rear or front, rear or front
    names = {int(tel.mRearTireCompoundIndex): rear, int(tel.mFrontTireCompoundIndex): front}
    out = [names.get(int(w.mCompoundIndex)) or LMU_COMPOUND_TYPES.get(int(w.mCompoundType)) for w in tel.mWheels]
    return out[0], out[1], out[2], out[3]


def _view_compounds(view: Rf2View) -> tuple[str | None, ...] | None:
    tel = view.player_telemetry
    return tyre_compounds(tel, view.per_wheel_compounds) if tel is not None else None


def _count_flag_invalid(player: Any) -> bool | None:
    flag = int(player.mCountLapFlag)
    if flag == COUNT_LAP_NOT_TIME:
        return True
    if flag == COUNT_LAP_AND_TIME:
        return False
    return None  # 0: laps not counted at all (before the start, garage)


def _last_lap_invalid(player: Any) -> bool | None:
    if int(player.mTotalLaps) <= 0:
        return None
    return float(player.mLastLapTime) <= 0.0


def _speed_kph(tel: Any) -> float:
    vx, vy, vz = (float(v) for v in tel.mLocalVel)
    return round(mps_to_kph(math.sqrt(vx * vx + vy * vy + vz * vz)), 1)


def _brake_bias(tel: Any) -> float | None:
    rear = float(tel.mRearBrakeBias)
    return round((1.0 - rear) * 100.0, 1) if 0.0 < rear < 1.0 else None


def _surface_temp(wheel: Any) -> float | None:
    temps = [float(t) for t in wheel.mTemperature]
    return kelvin_to_c(sum(temps) / 3.0) if all(t > 1.0 for t in temps) else None


def _wear_pct(wheel: Any) -> float | None:
    w = float(wheel.mWear)
    return round((1.0 - w) * 100.0, 2) if 0.0 < w <= 1.0 else None


DENT_SEVERITY_MAX = 2


def _dent_pct(tel: Any) -> float:
    """The worst body dent as percent; coarse, as the game only reports 0, 1 or 2 (0, 50, 100)."""
    return max(tel.mDentSeverity) / DENT_SEVERITY_MAX * 100.0


def _session_time_left(info: Any) -> float | None:
    end, now = float(info.mEndET), float(info.mCurrentET)
    return round(end - now, 1) if end > 0.0 and end >= now else None


def _total_laps(info: Any) -> int | None:
    laps = int(info.mMaxLaps)
    return laps if 0 < laps < 10000 else None  # INT32_MAX in timed sessions


# ---------------------------------------------------------------------- overrides


def resolve_flags(view: Rf2View) -> FlagsState:
    info, player = view.info, view.player
    phase = int(info.mGamePhase)
    yfs = int(info.mYellowFlagState)
    fcy = phase == PHASE_FCY or yfs in FCY_STATES
    racing = phase in (PHASE_GREEN, PHASE_FCY)
    sectors = tuple(
        FlagType.YELLOW if int(s) == SECTOR_YELLOW and racing else (FlagType.GREEN if racing else FlagType.NONE)
        for s in info.mSectorFlag
    )
    flag = FlagType.NONE
    if phase == PHASE_STOPPED:
        flag = FlagType.RED
    elif phase == PHASE_OVER and session_type_for(int(info.mSession)) == SessionType.RACE:
        flag = FlagType.CHEQUERED
    elif fcy or FlagType.YELLOW in sectors:
        flag = FlagType.YELLOW
    elif player is not None and int(player.mFlag) == FLAG_BLUE:
        flag = FlagType.BLUE
    elif racing:
        flag = FlagType.GREEN
    safety_car = SafetyCarStatus.NONE
    if fcy:
        safety_car = SafetyCarStatus.FULL
    elif phase in (PHASE_FORMATION, PHASE_COUNTDOWN):
        safety_car = SafetyCarStatus.FORMATION
    return FlagsState(flag=flag, safety_car=safety_car, safety_car_ending=fcy and yfs in FCY_ENDING_STATES,
                      sector_flags=sectors)  # type: ignore[arg-type]


def standings(view: Rf2View) -> StandingsState:
    """Every classified car, with the game's own gaps."""
    entries: list[DriverStanding] = []
    for v in sorted((v for v in view.vehicles if int(v.mPlace) > 0), key=lambda v: int(v.mPlace)):
        tel = view.telemetry.get(int(v.mID))
        leader = int(v.mPlace) == 1
        gap_leader = float(v.mTimeBehindLeader)
        gap_next = float(v.mTimeBehindNext)
        entries.append(DriverStanding(
            car_index=int(v.mID),
            driver_name=cstr(v.mDriverName) or None,
            position=int(v.mPlace),
            current_lap=int(v.mTotalLaps) + 1,
            lap_distance_m=round(float(v.mLapDist), 1),
            last_lap_ms=seconds_to_ms(v.mLastLapTime),
            best_lap_ms=seconds_to_ms(v.mBestLapTime),
            gap_to_leader_s=0.0 if leader else (round(gap_leader, 3) if gap_leader >= 0.0 else None),
            gap_to_car_ahead_s=None if leader else (round(gap_next, 3) if gap_next >= 0.0 else None),
            in_pits=bool(v.mInPits),
            tyre_compound=combine_compounds(*tyre_compounds(tel, view.per_wheel_compounds)) if tel is not None else None,
            pit_stops=int(v.mNumPitstops),
            sector=canonical_sector(v.mSector),
        ))
    player = int(view.player.mID) if view.player is not None else None
    return StandingsState(player_car_index=player, entries=entries)


class _ScoringOverride(FrameOverride[Rf2View]):
    """Overrides read the scoring block, once the game has loaded a session."""

    channels = frozenset({SCORING})

    def applies(self, view: Rf2View) -> bool:
        return bool(cstr(view.info.mTrackName))


class SessionOverride(_ScoringOverride):
    provides = ("session.session_uid",)

    def __init__(self, game_id: str) -> None:
        self.game_id = game_id
        self.tracker = _SessionTracker(game_id)

    def apply(self, view: Rf2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        key = (cstr(view.info.mTrackName), int(view.info.mSession))
        uid = self.tracker.update(key, float(view.info.mCurrentET), raw.timestamp_s)
        if frame.session is None:
            frame.session = SessionState(game_id=self.game_id, session_uid=uid)
        frame.session.session_uid = uid


class FlagsOverride(_ScoringOverride):
    provides = ("flags.flag", "flags.safety_car", "flags.safety_car_ending", "flags.sector_flags")

    def apply(self, view: Rf2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        frame.flags = resolve_flags(view)


class StandingsOverride(_ScoringOverride):
    provides = ("standings.player_car_index", "standings.entries")

    def apply(self, view: Rf2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        frame.standings = standings(view)


class TimingOverride(_ScoringOverride):
    """Own lap and sector times and lap validity, which must be able to become None (an
    untimed lap, a new lap's sectors, a new session's best)."""

    provides = (
        "own_car.last_lap_time_ms",
        "own_car.best_lap_time_ms",
        "own_car.sector1_time_ms",
        "own_car.sector2_time_ms",
        "own_car.current_lap_invalid",
        "own_car.last_lap_invalid",
    )

    def apply(self, view: Rf2View, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        player = view.player
        if player is None:
            return
        own = frame.own_car = frame.own_car or OwnCarState()
        own.last_lap_time_ms = seconds_to_ms(player.mLastLapTime)
        own.best_lap_time_ms = seconds_to_ms(player.mBestLapTime)
        s1, s2 = float(player.mCurSector1), float(player.mCurSector2)
        own.sector1_time_ms = seconds_to_ms(s1)
        own.sector2_time_ms = seconds_to_ms(s2 - s1) if s1 > 0.0 and s2 > 0.0 else None
        own.current_lap_invalid = _count_flag_invalid(player)
        own.last_lap_invalid = _last_lap_invalid(player)


class Rf2Decoder(FieldMapDecoder):
    """FieldMapDecoder over the logical ``scoring`` / ``telemetry`` channels.

    ``layouts`` maps each accepted source to its layout and its logical -> slot channels; a slot
    may serve both (LMU's single ``LMU_Data`` block), and the first source present wins.
    """

    def __init__(
        self,
        *,
        layouts: Mapping[str, tuple[Rf2Layout, Mapping[str, str]]],
        penalties: Rf2PenaltyTracker,
        track_limits: Callable[[Rf2View], tuple[float, float | None] | None],
        game_id: str,
        **kwargs: Any,
    ) -> None:
        overrides = [SessionOverride(game_id), FlagsOverride(), StandingsOverride(), TimingOverride()]
        super().__init__(overrides=overrides, game_id=game_id, **kwargs)
        self._layouts = dict(layouts)
        self._penalties = penalties
        self._track_limits = track_limits

    def prepare(self, raw: RawSnapshot) -> tuple[RawSnapshot, Rf2View | None]:
        for layout, channels in self._layouts.values():
            if channels[SCORING] not in raw.slots:
                continue
            logical = {
                name: RawSlot(channel=name, data=slot.data, timestamp_s=slot.timestamp_s, seq=slot.seq)
                for name, slot_channel in channels.items()
                if (slot := raw.slots.get(slot_channel)) is not None
            }
            scoring, telemetry = logical.get(SCORING), logical.get(TELEMETRY)
            view = parse_view(layout, scoring.data if scoring else None, telemetry.data if telemetry else None)
            return RawSnapshot(timestamp_s=raw.timestamp_s, slots=logical, events=raw.events), view
        return RawSnapshot(timestamp_s=raw.timestamp_s, slots={}, events=raw.events), None

    def derive_events(self, view: Rf2View, frame: CanonicalFrame) -> list[NativeEvent]:
        uid = frame.session.session_uid if frame.session is not None else None
        state = self._penalties.state(view, self._track_limits(view))
        if not uid or state is None:
            return []
        return self._penalties.events(uid, state, frame.timestamp_s)


@dataclass(frozen=True)
class Rf2FamilySpec(ShmGameSpec):
    """Field map, overrides, blocks and decoder factory for rF2; LmuSpec extends it."""

    game_id: str = "rf2"
    process_names: ClassVar[tuple[str, ...]] = ("rfactor2.exe",)
    pit_states: Mapping[int, str] = field(default_factory=lambda: dict(RF2_PIT_STATES))

    # ------------------------------------------------------------------ sources

    def sources(self) -> dict[str, tuple[Rf2Layout, dict[str, str]]]:
        """Data sources the decoder accepts, in priority order (name -> layout, channels)."""
        return {"rf2_plugin": (RF2_PLUGIN_LAYOUT, {SCORING: SCORING, TELEMETRY: TELEMETRY})}

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        layout = RF2_PLUGIN_LAYOUT
        return {
            TELEMETRY: ShmBlockSpec(RF2_BLOCK_NAMES[TELEMETRY], layout.telemetry_size, VersionBlock(),
                                    missing_hint=RF2_MISSING_HINT),
            SCORING: ShmBlockSpec(RF2_BLOCK_NAMES[SCORING], layout.scoring_size, VersionBlock(),
                                  missing_hint=RF2_MISSING_HINT),
        }

    # ------------------------------------------------------------------ field map

    def build_field_map(self) -> dict[str, FieldSpec]:
        game_id = self.game_id
        m: dict[str, FieldSpec] = {
            # session (scoring)
            "session.game_id": FieldSpec(SCORING, lambda _p, _c: game_id),
            "session.session_type": FieldSpec(SCORING, info_x(lambda i: session_type_for(int(i.mSession)))),
            "session.track_name": FieldSpec(SCORING, info_x(lambda i: cstr(i.mTrackName) or None)),
            "session.total_laps": FieldSpec(SCORING, info_x(_total_laps), min_val=1, max_val=1000),
            "session.session_time_left_s": FieldSpec(SCORING, info_x(_session_time_left), min_val=0.0),
            "session.track_length_m": FieldSpec(
                SCORING, info_x(lambda i: round(float(i.mLapDist), 1)), min_val=100.0, max_val=30000.0
            ),
            # own car: timing (scoring)
            "own_car.position": FieldSpec(SCORING, player_x(lambda p: int(p.mPlace)), min_val=1, max_val=128),
            "own_car.current_lap": FieldSpec(
                SCORING, player_x(lambda p: int(p.mTotalLaps) + 1), min_val=1, max_val=1000
            ),
            "own_car.current_lap_time_ms": FieldSpec(
                SCORING,
                view_x(lambda v: int((float(v.info.mCurrentET) - float(v.player.mLapStartET)) * MS_PER_S)
                       if float(v.player.mLapStartET) > 0.0 else None),
                min_val=0,
            ),
            "own_car.sector": FieldSpec(SCORING, player_x(lambda p: canonical_sector(p.mSector))),
            "own_car.lap_distance_m": FieldSpec(SCORING, player_x(lambda p: round(float(p.mLapDist), 1)), min_val=0.0),
            "own_car.in_pits": FieldSpec(SCORING, player_x(lambda p: bool(p.mInPits))),
            # own car: physics (telemetry)
            "own_car.speed_kph": FieldSpec(TELEMETRY, telem_x(_speed_kph), min_val=0.0, max_val=500.0),
            "own_car.gear": FieldSpec(TELEMETRY, telem_x(lambda t: int(t.mGear)), min_val=-1, max_val=10),
            "own_car.rpm": FieldSpec(TELEMETRY, telem_x(lambda t: int(t.mEngineRPM)), min_val=0, max_val=25000),
            # rF2's x axis runs the other way to the other games': negated so the map is not mirrored.
            "own_car.world_x": FieldSpec(TELEMETRY, telem_x(lambda t: round(0.0 - float(t.mPos[0]), 1))),
            "own_car.world_z": FieldSpec(TELEMETRY, telem_x(lambda t: round(float(t.mPos[2]), 1))),
            "own_car.throttle_pct": FieldSpec(TELEMETRY, telem_x(lambda t: t.mFilteredThrottle), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.brake_pct": FieldSpec(TELEMETRY, telem_x(lambda t: t.mFilteredBrake), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.steer_pct": FieldSpec(TELEMETRY, telem_x(lambda t: t.mFilteredSteering), transform=lambda v: round(float(v) * 100.0, 1), min_val=-100.0, max_val=100.0),
            "own_car.pit_limiter": FieldSpec(
                TELEMETRY, telem_x(lambda t: bool(t.mSpeedLimiter) if t.mSpeedLimiterAvailable else None)
            ),
            "own_car.brake_bias_pct": FieldSpec(TELEMETRY, telem_x(_brake_bias), min_val=1.0, max_val=99.0),
            # damage
            "own_car.aero_damage_pct": FieldSpec(TELEMETRY, telem_x(_dent_pct), min_val=0.0, max_val=100.0),
            "own_car.part_detached": FieldSpec(
                TELEMETRY, telem_x(lambda t: bool(t.mDetached) or any(w.mDetached for w in t.mWheels))
            ),
            "own_car.engine_overheating": FieldSpec(TELEMETRY, telem_x(lambda t: bool(t.mOverheating))),
            # fuel (litres -> kg)
            "fuel.fuel_in_tank_kg": FieldSpec(
                TELEMETRY, telem_x(lambda t: litres_to_kg(t.mFuel)), min_val=0.0, max_val=300.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                TELEMETRY, telem_x(lambda t: litres_to_kg(t.mFuelCapacity) or None),
                min_val=1.0, max_val=300.0,
            ),
            # tyres
            "tyres.compound": FieldSpec(
                TELEMETRY, view_x(lambda v: combine_compounds(*cs) if (cs := _view_compounds(v)) else None)),
            # weather
            "weather.air_temp_c": FieldSpec(
                SCORING, info_x(lambda i: round(float(i.mAmbientTemp), 1)), min_val=-40.0, max_val=80.0
            ),
            "weather.track_temp_c": FieldSpec(
                SCORING, info_x(lambda i: round(float(i.mTrackTemp), 1)), min_val=-40.0, max_val=90.0
            ),
            "weather.rain_pct": FieldSpec(
                SCORING, info_x(lambda i: round(float(i.mRaining) * 100.0, 1)), min_val=0.0, max_val=100.0
            ),
        }
        for i, c in enumerate(CORNERS):
            def wheel(fn: Callable[[Any], Any], idx: int = i) -> ExtractorFn:
                return telem_x(lambda t: fn(t.mWheels[idx]))

            m[f"tyres.{c}.compound"] = FieldSpec(
                TELEMETRY, view_x(lambda v, idx=i: cs[idx] if (cs := _view_compounds(v)) else None))
            m[f"tyres.{c}.wear_pct"] = FieldSpec(TELEMETRY, wheel(_wear_pct), min_val=0.0, max_val=100.0)
            m[f"tyres.{c}.surface_temp_c"] = FieldSpec(TELEMETRY, wheel(_surface_temp), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.inner_temp_c"] = FieldSpec(
                TELEMETRY, wheel(lambda w: kelvin_to_c(w.mTireCarcassTemperature)), min_val=-20.0, max_val=250.0
            )
            m[f"tyres.{c}.pressure_psi"] = FieldSpec(
                TELEMETRY, wheel(lambda w: kpa_to_psi(w.mPressure) or None),
                min_val=5.0, max_val=60.0,
            )
            m[f"tyres.{c}.brake_temp_c"] = FieldSpec(
                TELEMETRY, wheel(lambda w: kelvin_to_c(w.mBrakeTemp)), min_val=-20.0, max_val=1500.0
            )
        return m

    # ------------------------------------------------------------------ penalties and factory

    def stopped_pit_states(self) -> frozenset[int]:
        return frozenset(k for k, v in self.pit_states.items() if v == "stopped")

    def track_limits(self, view: Rf2View) -> tuple[float, float | None] | None:
        """(points, points per penalty) where the game exports track-limit points (LMU)."""
        return None

    def build_decoder(self) -> Rf2Decoder:
        return Rf2Decoder(
            layouts=self.sources(),
            penalties=Rf2PenaltyTracker(self.stopped_pit_states()),
            track_limits=self.track_limits,
            game_id=self.game_id,
            field_map=self.build_field_map(),
        )


RF2_SPEC = Rf2FamilySpec()
