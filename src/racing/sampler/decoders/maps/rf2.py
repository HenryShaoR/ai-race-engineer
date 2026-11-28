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

from dataclasses import dataclass, field
import hashlib
import math
from typing import Any, Callable, Iterable, Mapping

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    NativeEvent,
    FlagsState,
    FlagType,
    OwnCarState,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
)
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.decoders.field_map import FieldMapDecoder, FieldSpec
from racing.sampler.decoders.maps.rf2_structs import (
    RF2_PLUGIN_LAYOUT,
    Rf2Layout,
    Rf2View,
    cstr,
    parse_view,
)

FUEL_KG_PER_L = 0.75  # same conversion as the AC family
KELVIN = 273.15
KPA_TO_PSI = 0.1450377
CORNERS = ("fl", "fr", "rl", "rr")
VIEW_KEY = "rf2.view"
SCORING, TELEMETRY = "scoring", "telemetry"

PHASE_FORMATION, PHASE_COUNTDOWN, PHASE_GREEN = 3, 4, 5
PHASE_FCY, PHASE_STOPPED, PHASE_OVER = 6, 7, 8
SECTOR_YELLOW = 1
FLAG_BLUE = 6
COUNT_LAP_NOT_TIME, COUNT_LAP_AND_TIME = 1, 2
# mYellowFlagState 1-6: pending, pits closed, pit lead lap, pits open, last lap, resume.
FCY_STATES = frozenset(range(1, 7))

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


def seconds_to_ms(value: float) -> int | None:
    """Lap/sector seconds to ms; rF2 uses 0 or negative values for "no time"."""
    v = float(value)
    return int(round(v * 1000.0)) if math.isfinite(v) and v > 0.0 else None


def kelvin_to_c(value: float) -> float | None:
    v = float(value)
    return round(v - KELVIN, 1) if math.isfinite(v) and v > 1.0 else None  # 0 K = no data


def canonical_sector(raw: int) -> int | None:
    return {0: 3, 1: 1, 2: 2}.get(int(raw))


class _SessionTracker:
    """session_uid per (track, session); a clock that goes back more than 2 s is a restart."""

    def __init__(self, game_id: str) -> None:
        self.game_id = game_id
        self.uid: str | None = None
        self._key: tuple[Any, ...] | None = None
        self._last_et: float | None = None

    def update(self, track: str, session: int, et: float, ts: float) -> str:
        key = (track, session)
        restarted = key == self._key and self._last_et is not None and et < self._last_et - 2.0
        if self.uid is None or key != self._key or restarted:
            self._key = key
            raw = "|".join(str(k) for k in (self.game_id, *key, f"{ts:.3f}"))
            self.uid = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        self._last_et = et
        return self.uid


class Rf2Decoder(FieldMapDecoder):
    """FieldMapDecoder over the logical ``scoring`` / ``telemetry`` channels.

    ``channel_map`` maps logical channels to recorded/live slot channels; a slot may serve
    both (LMU's single ``LMU_Data`` block). Each tick the snapshot is parsed once into an
    ``Rf2View`` that the field extractors read from the parse cache.
    """

    def __init__(
        self,
        *,
        layouts: Mapping[str, tuple[Rf2Layout, Mapping[str, str]]],
        view_overrides: Iterable[ViewOverrideFn] = (),
        event_fn: ViewEventFn | None = None,
        **kwargs: Any,
    ) -> None:
        overrides = [self._wrap(fn) for fn in view_overrides]
        super().__init__(overrides=overrides, **kwargs)
        # source name -> (layout, logical channel -> slot channel); first source present wins
        self._layouts = dict(layouts)
        self._event_fn = event_fn
        self.view: Rf2View | None = None

    def _wrap(self, fn: ViewOverrideFn) -> Callable[[RawSnapshot, CanonicalFrame, set[str]], None]:
        def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
            if self.view is not None:
                fn(self.view, raw, frame, changed)
        return override

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        logical: dict[str, RawSlot] = {}
        layout: Rf2Layout | None = None
        for candidate, channels in self._layouts.values():
            if channels[SCORING] in raw.slots:
                layout = candidate
                for name, slot_channel in channels.items():
                    slot = raw.slots.get(slot_channel)
                    if slot is not None:
                        logical[name] = RawSlot(channel=name, data=slot.data,
                                                timestamp_s=slot.timestamp_s, seq=slot.seq)
                break
        view = None
        if layout is not None:
            scoring = logical.get(SCORING)
            telemetry = logical.get(TELEMETRY)
            view = parse_view(layout, scoring.data if scoring else None, telemetry.data if telemetry else None)
        self.view = view
        self._parsed_cache[VIEW_KEY] = view
        frame = super().decode(RawSnapshot(timestamp_s=raw.timestamp_s, slots=logical, events=raw.events))
        if view is not None and self._event_fn is not None:
            frame.native_events.extend(self._event_fn(view, frame, raw.timestamp_s))
        return frame


Extractor = Callable[[bytes, Mapping[str, Any]], Any]
ViewOverrideFn = Callable[[Rf2View, RawSnapshot, CanonicalFrame, set[str]], None]
ViewEventFn = Callable[[Rf2View, CanonicalFrame, float], list[NativeEvent]]


class PenaltyTracker:
    """Native penalty events from the player's penalty count (and LMU's track-limit points).

    rF2 and LMU only say how many penalties are outstanding, not which kind, so:
    - a count that rises is a ``PENA`` event (kind unknown, never a time penalty);
    - a count that falls is served: ``SGSV`` if the car was stopped in its box on this or the
      previous update (rF2 clears a stop-and-go when the car stops), else ``DTSV`` (LMU cleared
      a drive-through at the pit exit);
    - each new whole track-limit penalty point (LMU) is a ``PENA`` warning.
    Baselines reset per session, so a restart's zeroed counters raise nothing.
    """

    def __init__(self, stopped_states: frozenset[int]) -> None:
        self.stopped_states = stopped_states
        self._uid: str | None = None
        self._penalties: int | None = None
        self._was_stopped = False
        self._points: int | None = None

    def events(
        self,
        view: Rf2View,
        uid: str | None,
        ts: float,
        track_limits: tuple[float, float | None] | None = None,
    ) -> list[NativeEvent]:
        player = view.player
        if player is None or uid is None:
            return []
        count = int(player.mNumPenalties)
        stopped = int(player.mPitState) in self.stopped_states
        # Every step counts (LMU shows 0.25 points per step to the driver): seen live, a cut
        # kept for ~4 s without giving the advantage back added one step.
        points = float(track_limits[0]) if track_limits is not None else None
        if uid != self._uid:
            self._uid, self._penalties, self._was_stopped, self._points = uid, count, stopped, points
            return []
        out: list[NativeEvent] = []
        lap = int(player.mTotalLaps) + 1
        if self._penalties is not None and count > self._penalties:
            out.append(NativeEvent(code="PENA", timestamp_s=ts, payload={
                "penalty": "pending_penalty",
                "infringement": "unknown",
                "category": "penalty",
                "summary": (
                    "Penalty to serve in the pit lane (the game does not say whether it is a "
                    "drive-through or a stop-and-go)"
                ),
                "pending_penalties": count,
                "is_player": True,
                "lap": lap,
            }))
        elif self._penalties is not None and count < self._penalties:
            # Cleared while stopped: a stop-and-go, or (LMU) a time penalty served during the
            # stop; the game does not say which. Cleared on the move: a drive-through.
            if stopped or self._was_stopped:
                out.append(NativeEvent(code="SGSV", timestamp_s=ts, payload={
                    "penalty": "served_while_stopped", "pending_penalties": count,
                    "is_player": True, "inferred_from": "pit_state"}))
            else:
                out.append(NativeEvent(code="DTSV", timestamp_s=ts, payload={
                    "pending_penalties": count, "is_player": True, "inferred_from": "pit_state"}))
        if track_limits is not None and points is not None and self._points is not None and points > self._points:
            total, per_penalty = track_limits
            limit = f"; a penalty follows at {per_penalty:g} points" if per_penalty else ""
            out.append(NativeEvent(code="PENA", timestamp_s=ts, payload={
                "penalty": "track_limits_warning",
                "infringement": "track_limits",
                "category": "warning",
                "summary": f"Track limits: {total:g} penalty points{limit}",
                "track_limits_points": total,
                "is_player": True,
                "lap": lap,
            }))
        self._penalties, self._was_stopped, self._points = count, stopped, points
        return out


def _view(cache: Mapping[str, Any]) -> Rf2View | None:
    return cache.get(VIEW_KEY)


def info_x(fn: Callable[[Any], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        view = _view(cache)
        return fn(view.info) if view is not None else None
    return extract


def player_x(fn: Callable[[Any], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        view = _view(cache)
        return fn(view.player) if view is not None and view.player is not None else None
    return extract


def view_x(fn: Callable[[Rf2View], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        view = _view(cache)
        return fn(view) if view is not None and view.player is not None else None
    return extract


def telem_x(fn: Callable[[Any], Any]) -> Extractor:
    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        view = _view(cache)
        tel = view.player_telemetry if view is not None else None
        return fn(tel) if tel is not None else None
    return extract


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
    return round(math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6, 1)


def _brake_bias(tel: Any) -> float | None:
    rear = float(tel.mRearBrakeBias)
    return round((1.0 - rear) * 100.0, 1) if 0.0 < rear < 1.0 else None


def _surface_temp(wheel: Any) -> float | None:
    temps = [float(t) for t in wheel.mTemperature]
    return kelvin_to_c(sum(temps) / 3.0) if all(t > 1.0 for t in temps) else None


def _wear_pct(wheel: Any) -> float | None:
    w = float(wheel.mWear)
    return round((1.0 - w) * 100.0, 2) if 0.0 < w <= 1.0 else None


def _session_time_left(info: Any) -> float | None:
    end, now = float(info.mEndET), float(info.mCurrentET)
    return round(end - now, 1) if end > 0.0 and end >= now else None


def _total_laps(info: Any) -> int | None:
    laps = int(info.mMaxLaps)
    return laps if 0 < laps < 10000 else None  # INT32_MAX in timed sessions


@dataclass
class _OverrideState:
    session: _SessionTracker


@dataclass(frozen=True)
class Rf2FamilySpec:
    """Field map, overrides, blocks and decoder factory for rF2; LmuSpec extends it."""

    game_id: str = "rf2"
    pit_states: Mapping[int, str] = field(default_factory=lambda: dict(RF2_PIT_STATES))

    # ------------------------------------------------------------------ sources

    def sources(self) -> dict[str, tuple[Rf2Layout, dict[str, str]]]:
        """Data sources the decoder accepts, in priority order (name -> layout, channels)."""
        return {"rf2_plugin": (RF2_PLUGIN_LAYOUT, {SCORING: SCORING, TELEMETRY: TELEMETRY})}

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        layout = RF2_PLUGIN_LAYOUT
        return {
            TELEMETRY: ShmBlockSpec(RF2_BLOCK_NAMES[TELEMETRY], layout.telemetry_size, 0,
                                    version_block=True, missing_hint=RF2_MISSING_HINT),
            SCORING: ShmBlockSpec(RF2_BLOCK_NAMES[SCORING], layout.scoring_size, 0,
                                  version_block=True, missing_hint=RF2_MISSING_HINT),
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
                view_x(lambda v: int((float(v.info.mCurrentET) - float(v.player.mLapStartET)) * 1000.0)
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
            "own_car.pit_limiter": FieldSpec(
                TELEMETRY, telem_x(lambda t: bool(t.mSpeedLimiter) if t.mSpeedLimiterAvailable else None)
            ),
            "own_car.brake_bias_pct": FieldSpec(TELEMETRY, telem_x(_brake_bias), min_val=1.0, max_val=99.0),
            # fuel (litres -> kg)
            "fuel.fuel_in_tank_kg": FieldSpec(
                TELEMETRY, telem_x(lambda t: round(float(t.mFuel) * FUEL_KG_PER_L, 3)), min_val=0.0, max_val=300.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                TELEMETRY, telem_x(lambda t: round(float(t.mFuelCapacity) * FUEL_KG_PER_L, 3) or None),
                min_val=1.0, max_val=300.0,
            ),
            # tyres
            "tyres.compound": FieldSpec(TELEMETRY, telem_x(lambda t: cstr(t.mFrontTireCompoundName) or None)),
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
            def wheel(fn: Callable[[Any], Any], idx: int = i) -> Extractor:
                return telem_x(lambda t: fn(t.mWheels[idx]))

            m[f"tyres.{c}.wear_pct"] = FieldSpec(TELEMETRY, wheel(_wear_pct), min_val=0.0, max_val=100.0)
            m[f"tyres.{c}.surface_temp_c"] = FieldSpec(TELEMETRY, wheel(_surface_temp), min_val=-20.0, max_val=250.0)
            m[f"tyres.{c}.inner_temp_c"] = FieldSpec(
                TELEMETRY, wheel(lambda w: kelvin_to_c(w.mTireCarcassTemperature)), min_val=-20.0, max_val=250.0
            )
            m[f"tyres.{c}.pressure_psi"] = FieldSpec(
                TELEMETRY, wheel(lambda w: round(float(w.mPressure) * KPA_TO_PSI, 2) or None),
                min_val=5.0, max_val=60.0,
            )
            m[f"tyres.{c}.brake_temp_c"] = FieldSpec(
                TELEMETRY, wheel(lambda w: kelvin_to_c(w.mBrakeTemp)), min_val=-20.0, max_val=1500.0
            )
        return m

    # ------------------------------------------------------------------ flags

    def resolve_flags(self, view: Rf2View) -> FlagsState:
        info, player = view.info, view.player
        phase = int(info.mGamePhase)
        fcy = phase == PHASE_FCY or int(info.mYellowFlagState) in FCY_STATES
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
        return FlagsState(flag=flag, safety_car=safety_car, sector_flags=sectors)  # type: ignore[arg-type]

    # ------------------------------------------------------------------ standings and extras

    def standings(self, view: Rf2View) -> StandingsState:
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
                tyre_compound=(cstr(tel.mFrontTireCompoundName) or None) if tel is not None else None,
                pit_stops=int(v.mNumPitstops),
                sector=canonical_sector(v.mSector),
            ))
        player = int(view.player.mID) if view.player is not None else None
        return StandingsState(player_car_index=player, entries=entries)

    def extras(self, view: Rf2View) -> dict[str, Any]:
        player = view.player
        out: dict[str, Any] = {
            "game_phase": int(view.info.mGamePhase),
            "yellow_flag_state": int(view.info.mYellowFlagState),
        }
        if player is not None:
            state = int(player.mPitState)
            out.update(
                pit_state=self.pit_states.get(state, str(state)),
                penalties=int(player.mNumPenalties),
                finish_status=int(player.mFinishStatus),
            )
        return out

    # ------------------------------------------------------------------ overrides

    # Own-car timing that must be able to become None (an untimed lap, a new lap's sectors, a
    # new session's best): the field map keeps the previous value when an extractor returns None.
    TIMING_FIELDS = (
        "own_car.last_lap_time_ms",
        "own_car.best_lap_time_ms",
        "own_car.sector1_time_ms",
        "own_car.sector2_time_ms",
        "own_car.current_lap_invalid",
        "own_car.last_lap_invalid",
    )

    def apply_timing(self, player: Any, own: OwnCarState) -> None:
        own.last_lap_time_ms = seconds_to_ms(player.mLastLapTime)
        own.best_lap_time_ms = seconds_to_ms(player.mBestLapTime)
        s1, s2 = float(player.mCurSector1), float(player.mCurSector2)
        own.sector1_time_ms = seconds_to_ms(s1)
        own.sector2_time_ms = seconds_to_ms(s2 - s1) if s1 > 0.0 and s2 > 0.0 else None
        own.current_lap_invalid = _count_flag_invalid(player)
        own.last_lap_invalid = _last_lap_invalid(player)

    def native_override_fields(self) -> tuple[str, ...]:
        return (
            *self.TIMING_FIELDS,
            "session.session_uid",
            "standings.player_car_index",
            "standings.entries",
            "flags.flag",
            "flags.safety_car",
            "flags.sector_flags",
        )

    def override_channels(self) -> dict[str, tuple[str, ...]]:
        return {"session": (SCORING,), "standings": (SCORING,), "flags": (SCORING,), "own_car": (SCORING,)}

    def build_overrides(self, state: _OverrideState) -> list[ViewOverrideFn]:
        game_id = self.game_id

        def override(view: Rf2View, raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
            if SCORING not in changed:
                return
            track = cstr(view.info.mTrackName)
            if not track:
                return  # the game has not loaded a session yet
            uid = state.session.update(track, int(view.info.mSession), float(view.info.mCurrentET), raw.timestamp_s)
            if frame.session is None:
                frame.session = SessionState(game_id=game_id, session_uid=uid)
            frame.session.session_uid = uid
            frame.flags = self.resolve_flags(view)
            frame.standings = self.standings(view)
            if view.player is not None:
                frame.own_car = frame.own_car or OwnCarState()
                self.apply_timing(view.player, frame.own_car)
            frame.extras.update(self.extras(view))

        return [override]

    # ------------------------------------------------------------------ events

    def stopped_pit_states(self) -> frozenset[int]:
        return frozenset(k for k, v in self.pit_states.items() if v == "stopped")

    def track_limits(self, view: Rf2View) -> tuple[float, float | None] | None:
        """(points, points per penalty) where the game exports track-limit points (LMU)."""
        return None

    def build_event_fn(self) -> ViewEventFn:
        tracker = PenaltyTracker(self.stopped_pit_states())

        def events(view: Rf2View, frame: CanonicalFrame, ts: float) -> list[NativeEvent]:
            uid = frame.session.session_uid if frame.session is not None else None
            return tracker.events(view, uid or None, ts, self.track_limits(view))

        return events

    # ------------------------------------------------------------------ factory

    def build_decoder(self) -> Rf2Decoder:
        state = _OverrideState(session=_SessionTracker(self.game_id))
        return Rf2Decoder(
            layouts=self.sources(),
            view_overrides=self.build_overrides(state),
            event_fn=self.build_event_fn(),
            game_id=self.game_id,
            field_map=self.build_field_map(),
            override_channels=self.override_channels(),
            native_override_fields=self.native_override_fields(),
        )


RF2_SPEC = Rf2FamilySpec()
