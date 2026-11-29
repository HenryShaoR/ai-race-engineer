"""Assetto Corsa Competizione shared-memory decoder: AC's map with ACC additions and removals.

Verified against ACC 1.7 (sm 1.9). Differences from AC seen in the recordings:
- tyreWear, tyreTempI/M/O and static.trackSPlineLength are always 0 -> wear, surface temperature,
  track length and lap distance are unavailable.
- graphics.isValidLap stays 1 even when the lap time is deleted -> lap validity comes from the
  UDP broadcasting API when it is enabled (``AccSpec(broadcast=True)``), else unavailable.
- physics.brakeBias needs a per-car offset to match the in-car display (720S GT3 Evo: raw 0.75
  shown as 58 %). Offsets live in acc_brake_bias.yaml next to this file (editable); cars not listed there
  report no brake bias rather than a wrong one.
- The player's own flag never shows yellow; yellows come from GlobalYellow / GlobalYellow1..3.
- graphics.lastSectorTime is the cumulative split (AC: the sector's own time).
- GlobalRed is set during the start procedure (grid and formation lap) until the race goes
  green. In a race before the first lap is completed it is decoded as a formation
  (safety_car=formation, flag none) instead of a red flag; later it is a real red flag.
- The player's own white flag (4) means "slow car ahead" (seen on lap 1 right after sector
  yellows); the last-lap white is GlobalWhite only.
- graphics.penalty holds the active penalty (ACC_PENALTY_TYPE; 11 = DSQ for pit speeding was
  observed with penalties enabled). A new non-zero value becomes a PENA native event, which
  the event sink turns into penalty_issued.
- Extra data: TC/ABS/engine map levels, brake pad life, rain intensity, track grip, sessionIndex.

With ``broadcast=True`` the decoder also reads the ``udp.*`` channels of AccBroadcastBuffer
(see acc_standings.py): other cars, gaps, own lap validity, track length and lap distance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    NativeEvent,
    OwnCarState,
    SafetyCarStatus,
    SessionType,
)
from racing.common.config import SamplerConfig
from racing.common.units import CORNERS
from racing.sampler.buffers.acc_broadcast import AccBroadcastBuffer, resolve_client_settings
from racing.sampler.buffers.base import RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.composite import CompositeBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.components.penalties import PenaltyCategory, penalty_issued, penalty_served
from racing.sampler.decoders.field_map import FieldSpec
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import TransportExtension
from racing.sampler.games.ac.ac import (
    AC_FLAGS,
    AC_SESSION_TYPES,
    AcSpec,
    AcView,
    FlagsOverride,
    SectorOverride,
    SessionOverride,
    damage_pct,
)
from racing.sampler.games.ac.broadcast import BroadcastOverride
from racing.sampler.games.ac.structs import ACC_STRUCTS, wstr

logger = logging.getLogger("racing.sampler.acc")

# Damage scales, calibrated from crash recordings (2026-11-29):
# - carDamage is front, rear, left, right, then their sum, with no upper bound. A front hit that
#   brought out the meatball read 82; a wreck that left the car without power read 633. 100 %
#   is taken as ACC_CAR_DESTROYED_DAMAGE, and the sum is left out so one zone is measured.
# - suspensionDamage is a 0-1 fraction per corner (FL, FR, RL, RR).
ACC_CAR_DESTROYED_DAMAGE = 600.0
ACC_CAR_DAMAGE_PCT_PER_UNIT = 100.0 / ACC_CAR_DESTROYED_DAMAGE
ACC_CAR_DAMAGE_ZONES = 4  # carDamage[4] is the sum of these
SUSPENSION_DAMAGE_PCT_PER_UNIT = 100.0

# carModel -> percentage points added to physics.brakeBias * 100 to match the in-car display.
BRAKE_BIAS_FILE = Path(__file__).with_name("acc_brake_bias.yaml")


def load_brake_bias_offsets(path: Path | str | None = None) -> dict[str, float]:
    """Read per-car brake bias offsets from YAML; invalid entries are skipped with a warning."""
    import yaml

    file = Path(path) if path is not None else BRAKE_BIAS_FILE
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        logger.warning("ACC brake bias offsets file %s not found; brake bias unavailable", file)
        return {}
    except yaml.YAMLError as exc:
        logger.error("Cannot parse ACC brake bias offsets file %s: %s", file, exc)
        return {}
    raw = data.get("offsets") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        logger.error("%s: expected an 'offsets:' mapping of carModel -> offset", file)
        return {}
    offsets: dict[str, float] = {}
    for car, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -50 <= value <= 50:
            logger.warning("%s: ignoring brake bias offset %r for %r (expected a number)", file, value, car)
            continue
        offsets[str(car)] = float(value)
    return offsets

ACC_SESSION_TYPES: dict[int, SessionType] = {
    **AC_SESSION_TYPES,
    3: SessionType.PRACTICE,  # hotlap
    4: SessionType.PRACTICE,  # hotstint
    5: SessionType.QUALIFYING,  # superpole
}

# Own flag 4 is "slow car ahead" in ACC, not the last-lap white (that is GlobalWhite).
ACC_FLAGS: dict[int, FlagType] = {**AC_FLAGS, 4: FlagType.NONE, 7: FlagType.GREEN, 8: FlagType.ORANGE}

# ACC_PENALTY_TYPE -> (penalty, infringement, category, stop_go_seconds)
ACC_PENALTIES: dict[int, tuple[str, str, str, int | None]] = {
    1: ("drive_through", "track_limits_cutting", "penalty", None),
    2: ("stop_go", "track_limits_cutting", "penalty", 10),
    3: ("stop_go", "track_limits_cutting", "penalty", 20),
    4: ("stop_go", "track_limits_cutting", "penalty", 30),
    5: ("disqualified", "track_limits_cutting", "disqualification", None),
    6: ("best_lap_time_removed", "track_limits_cutting", "lap_invalidated", None),
    7: ("drive_through", "pit_lane_speeding", "penalty", None),
    8: ("stop_go", "pit_lane_speeding", "penalty", 10),
    9: ("stop_go", "pit_lane_speeding", "penalty", 20),
    10: ("stop_go", "pit_lane_speeding", "penalty", 30),
    11: ("disqualified", "pit_lane_speeding", "disqualification", None),
    12: ("best_lap_time_removed", "pit_lane_speeding", "lap_invalidated", None),
    13: ("disqualified", "ignored_mandatory_pit_stop", "disqualification", None),
    14: ("post_race_time_penalty", "post_race_time", "penalty", None),
    15: ("disqualified", "trolling", "disqualification", None),
    16: ("disqualified", "pit_entry_violation", "disqualification", None),
    17: ("disqualified", "pit_exit_violation", "disqualification", None),
    18: ("disqualified", "wrong_way_driving", "disqualification", None),
    19: ("drive_through", "ignored_driver_stint", "penalty", None),
    20: ("disqualified", "ignored_driver_stint", "disqualification", None),
    21: ("disqualified", "exceeded_driver_stint_limit", "disqualification", None),
}


def describe_acc_penalty(code: int, penalty_time_s: float) -> dict[str, Any]:
    """``penalty_issued`` arguments for an ACC_PENALTY_TYPE code."""
    penalty, infringement, category, stop_go_s = ACC_PENALTIES.get(
        code, (f"unknown_{code}", "unknown", PenaltyCategory.OTHER, None)
    )
    out: dict[str, Any] = {
        "penalty": penalty,
        "infringement": infringement,
        "category": category,
        "penalty_type": int(code),
    }
    infr = infringement.replace("_", " ")
    if stop_go_s is not None:
        out["stop_go_seconds"] = stop_go_s
        summary = f"{stop_go_s} second stop-and-go penalty for {infr}"
    elif penalty == "post_race_time_penalty" and penalty_time_s > 0:
        out["penalty_seconds"] = round(float(penalty_time_s), 1)
        summary = f"{out['penalty_seconds']:g} second post-race time penalty"
    elif category == PenaltyCategory.DISQUALIFICATION:
        summary = f"Disqualified for {infr}"
    else:
        summary = f"{penalty.replace('_', ' ').capitalize()} for {infr}"
    out["summary"] = summary
    return out


# rainIntensity: 0 none, 1 drizzle, 2 light, 3 medium, 4 heavy, 5 thunderstorm
ACC_RAIN: dict[int, tuple[str, float]] = {
    0: ("dry", 0.0),
    1: ("drizzle", 10.0),
    2: ("light_rain", 30.0),
    3: ("medium_rain", 55.0),
    4: ("heavy_rain", 80.0),
    5: ("storm", 100.0),
}

ACC_TRACK_GRIP: dict[int, str] = {
    0: "green",
    1: "fast",
    2: "optimum",
    3: "greasy",
    4: "damp",
    5: "wet",
    6: "flooded",
}

# Fields AC maps natively that ACC leaves at zero or reports unreliably.
ACC_REMOVED_FIELDS: frozenset[str] = frozenset(
    {
        "session.track_length_m",
        "own_car.brake_bias_pct",  # needs a per-car offset: set by the brake_bias override
        *(f"tyres.{c}.wear_pct" for c in CORNERS),
        *(f"tyres.{c}.surface_temp_c" for c in CORNERS),
    }
)


@dataclass(frozen=True)
class AccSpec(AcSpec):
    """ACC extends AC: same channels and override logic, different structs and field set."""

    game_id: str = "acc"
    structs: Mapping[str, type] = field(default_factory=lambda: dict(ACC_STRUCTS))
    session_types: Mapping[int, SessionType] = field(default_factory=lambda: dict(ACC_SESSION_TYPES))
    flags: Mapping[int, FlagType] = field(default_factory=lambda: dict(ACC_FLAGS))
    brake_bias_file: Path | None = None  # None -> acc_brake_bias.yaml next to this module
    broadcast: bool = False  # also decode the UDP broadcasting channels (udp.*)

    def with_broadcast(self, enabled: bool = True) -> AccSpec:
        return replace(self, broadcast=enabled)

    def extension(self) -> TransportExtension | None:
        return None if self.broadcast else AccBroadcastExtension(self)

    def build_field_map(self) -> dict[str, FieldSpec]:
        m = {k: v for k, v in super().build_field_map().items() if k not in ACC_REMOVED_FIELDS}
        m.update(
            {
                "own_car.tc_level": FieldSpec("graphics", self.g("TC"), min_val=0, max_val=20),
                "own_car.abs_level": FieldSpec("graphics", self.g("ABS"), min_val=0, max_val=20),
                # EngineMap is 0-based; the in-car display counts from 1.
                "own_car.engine_map": FieldSpec("graphics", self.g("EngineMap", lambda v: f"map {int(v) + 1}")),
                "tyres.compound": FieldSpec(
                    "graphics",
                    self.g("tyreCompound", lambda v: (wstr(v).replace("_compound", "") or None)),
                ),
                "own_car.aero_damage_pct": FieldSpec(
                    "physics",
                    self.p("carDamage", lambda v: damage_pct(v[:ACC_CAR_DAMAGE_ZONES], ACC_CAR_DAMAGE_PCT_PER_UNIT)),
                ),
                "own_car.suspension_damage_pct": FieldSpec(
                    "physics", self.p("suspensionDamage", lambda v: damage_pct(v, SUSPENSION_DAMAGE_PCT_PER_UNIT))
                ),
                "weather.weather_condition": FieldSpec(
                    "graphics", self.g("rainIntensity", lambda v: ACC_RAIN.get(int(v), (None, None))[0])
                ),
                "weather.rain_pct": FieldSpec(
                    "graphics", self.g("rainIntensity", lambda v: ACC_RAIN.get(int(v), (None, None))[1])
                ),
                "weather.track_grip": FieldSpec(
                    "graphics", self.g("trackGripStatus", lambda v: ACC_TRACK_GRIP.get(int(v)))
                ),
            }
        )
        for i, c in enumerate(CORNERS):
            m[f"tyres.{c}.brake_pad_mm"] = FieldSpec(
                "physics", self.corner("padLife", i), min_val=0.0, max_val=60.0
            )
        return m

    def overrides(self) -> list[FrameOverride[AcView]]:
        # ACC's shared memory has no usable lap distance (the spline length is 0).
        out: list[FrameOverride[AcView]] = [
            SessionOverride(self), SectorOverride(self), AccFlagsOverride(self),
            BrakeBiasOverride(load_brake_bias_offsets(self.brake_bias_file), self.brake_bias_file),
            EngineFailureOverride(),
        ]
        if self.broadcast:
            out.append(BroadcastOverride())
        return out

    def sector2_time(self, last_sector_ms: int | None, sector1_ms: int | None) -> int | None:
        """ACC reports lastSectorTime as the cumulative split from the start of the lap."""
        if last_sector_ms is None or sector1_ms is None or last_sector_ms <= sector1_ms:
            return None
        return last_sector_ms - sector1_ms

    def session_key(self, graphics: Any, static: Any) -> tuple[Any, ...]:
        return (*super().session_key(graphics, static), int(graphics.sessionIndex))

    def resolve_flag(self, graphics: Any) -> FlagType:
        """Combine race-control globals with the player's own flag, most important first."""
        own = self.flags.get(int(graphics.flag), FlagType.NONE)
        any_yellow = bool(
            graphics.GlobalYellow or graphics.GlobalYellow1 or graphics.GlobalYellow2 or graphics.GlobalYellow3
        )
        if graphics.GlobalRed:
            return FlagType.NONE if self.in_start_procedure(graphics) else FlagType.RED
        if graphics.GlobalChequered or own == FlagType.CHEQUERED:
            return FlagType.CHEQUERED
        if own in (FlagType.BLACK, FlagType.ORANGE, FlagType.PENALTY):
            return own
        if any_yellow or own == FlagType.YELLOW:
            return FlagType.YELLOW
        if own == FlagType.BLUE:
            return FlagType.BLUE
        if graphics.GlobalWhite or own == FlagType.WHITE:
            return FlagType.WHITE
        if graphics.GlobalGreen or own == FlagType.GREEN:
            return FlagType.GREEN
        return FlagType.NONE

    def graphics_events(self, prev: Any, curr: Any, ts: float) -> list[NativeEvent]:
        """Emit a PENA native event whenever a new non-zero penalty becomes active."""
        code = int(curr.penalty)
        prev_code = int(prev.penalty) if prev is not None else 0
        if code == prev_code:
            return []
        if code == 0:
            served = ACC_PENALTIES.get(prev_code, ("", "", "", None))[0]
            if served in ("drive_through", "stop_go"):
                return [penalty_served(ts, drive_through=served == "drive_through", penalty_type=prev_code)]
            return []
        return [penalty_issued(ts, lap=int(curr.completedLaps) + 1, **describe_acc_penalty(code, float(curr.penaltyTime)))]

    def in_start_procedure(self, graphics: Any) -> bool:
        """Red lights on the grid / formation lap of a race, before any lap is completed."""
        return (
            bool(graphics.GlobalRed)
            and self.session_types.get(int(graphics.session)) == SessionType.RACE
            and int(graphics.completedLaps) == 0
        )

    def apply_flags(self, graphics: Any, flags: FlagsState) -> None:
        flags.flag = self.resolve_flag(graphics)
        flags.safety_car = (
            SafetyCarStatus.FORMATION if self.in_start_procedure(graphics) else SafetyCarStatus.NONE
        )
        clear = FlagType.GREEN if graphics.GlobalGreen else FlagType.NONE
        flags.sector_flags = tuple(  # type: ignore[assignment]
            FlagType.YELLOW if y else clear
            for y in (graphics.GlobalYellow1, graphics.GlobalYellow2, graphics.GlobalYellow3)
        )



class AccFlagsOverride(FlagsOverride):
    provides = ("flags.flag", "flags.sector_flags", "flags.safety_car")


class BrakeBiasOverride(FrameOverride[AcView]):
    """Front brake bias as shown in the car: the raw value plus a per-car offset.

    Cars without a known offset report no brake bias rather than a wrong one (logged once).
    """

    channels = frozenset({"physics", "static"})
    provides = ("own_car.brake_bias_pct",)

    def __init__(self, offsets: Mapping[str, float], source: Path | None) -> None:
        self.offsets = offsets
        self.source = source or BRAKE_BIAS_FILE
        self.unknown_logged: set[str] = set()

    def applies(self, view: AcView) -> bool:
        return view.physics is not None and view.static is not None

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        car = wstr(view.static.carModel)
        offset = self.offsets.get(car)
        if offset is None:
            if car and car not in self.unknown_logged:
                self.unknown_logged.add(car)
                logger.info("No brake bias offset for ACC car %r in %s; brake bias unavailable", car, self.source)
            return
        raw_bias = float(view.physics.brakeBias)
        if raw_bias <= 0.0:
            return
        frame.own_car = frame.own_car or OwnCarState()
        frame.own_car.brake_bias_pct = round(raw_bias * 100.0 + offset, 1)


class EngineFailure:
    """Whether the engine has failed, from ACC's isEngineRunning.

    It is armed when the engine stops while the car is moving (a session start, a pit box or a
    restart happen at a standstill), and fails once it stayed off for ``hold_s`` while the
    driver asked for power (throttle or starter). A stall restarted at once is not a failure.
    It stays failed until the engine runs again. Checked against crash recordings: a wreck that
    left the car without power, and a crash with stalls restarted within 0.1 s.
    """

    def __init__(self, hold_s: float = 3.0, moving_kph: float = 5.0, throttle: float = 0.5) -> None:
        self.hold_s = hold_s
        self.moving_kph = moving_kph
        self.throttle = throttle
        self.failed = False
        self._was_running = False
        self._armed = False
        self._demand_since: float | None = None

    def observe(self, physics: Any, ts: float) -> bool:
        if physics.isEngineRunning:
            self.failed = self._armed = False
            self._was_running = True
            self._demand_since = None
            return False
        if self._was_running and float(physics.speedKmh) >= self.moving_kph:
            self._armed = True
        self._was_running = False
        if self.failed or not self._armed:
            return self.failed
        if float(physics.gas) < self.throttle and not physics.starterEngineOn:
            self._demand_since = None
            return False
        if self._demand_since is None:
            self._demand_since = ts
        self.failed = ts - self._demand_since >= self.hold_s
        return self.failed


class EngineFailureOverride(FrameOverride[AcView]):
    """own_car.engine_failed from the engine staying off (see EngineFailure)."""

    channels = frozenset({"physics"})
    provides = ("own_car.engine_failed",)

    def __init__(self) -> None:
        self.engine = EngineFailure()

    def applies(self, view: AcView) -> bool:
        # ACC's all-zero physics block before the car is loaded says nothing about the engine.
        return view.physics is not None and int(view.physics.packetId) != 0 and float(view.physics.fuel) > 0.0

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        frame.own_car = frame.own_car or OwnCarState()
        frame.own_car.engine_failed = self.engine.observe(view.physics, raw.timestamp_s)


def build_acc_broadcast_buffer(cfg: SamplerConfig) -> AccBroadcastBuffer:
    """ACC broadcasting client from config, with ``auto`` values read from broadcasting.json."""
    bc = cfg.games.acc.broadcast
    port, password, command_password, warnings = resolve_client_settings(
        port=bc.port, password=bc.password, command_password=bc.command_password
    )
    for warning in warnings:
        logger.warning(warning)
    return AccBroadcastBuffer(
        host=bc.host,
        port=port,
        connection_password=password,
        command_password=command_password,
        update_interval_ms=bc.update_ms,
    )


class AccBroadcastExtension(TransportExtension):
    """ACC's UDP broadcasting API (other cars, gaps, lap validity) next to shared memory."""

    description = "UDP broadcasting"

    def __init__(self, spec: AccSpec) -> None:
        self.spec = spec.with_broadcast()

    def enabled(self, cfg: SamplerConfig) -> bool:
        return cfg.games.acc.broadcast.enabled

    def build_decoder(self) -> GameDecoder:
        return self.spec.build_decoder()

    def build_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        shm = self.spec.with_broadcast(False).build_base_live_buffer(cfg)
        return CompositeBuffer([shm, build_acc_broadcast_buffer(cfg)], required=[True, False])


ACC_SPEC = AccSpec()
