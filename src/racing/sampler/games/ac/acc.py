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
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar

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
from racing.common.events.penalties import PenaltyCategory, PenaltyKind
from racing.common.units import CORNERS
from racing.sampler.buffers.acc_broadcast import AccBroadcastBuffer, resolve_client_settings
from racing.sampler.buffers.base import RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.composite import CompositeBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.components.penalties import penalty_issued, penalty_served
from racing.sampler.decoders.field_map import FieldSpec
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import TransportExtension
from racing.sampler.games.ac.ac import (
    AC_FLAGS,
    AC_SESSION_TYPES,
    AcSpec,
    AcView,
    CarDamageScale,
    FlagsOverride,
    SectorOverride,
    SessionOverride,
    damage_pct,
)
from racing.sampler.games.ac.broadcast import BroadcastOverride
from racing.sampler.games.ac.structs import ACC_STRUCTS, wstr

logger = logging.getLogger("racing.sampler.acc")

# Damage scales, from crash recordings (2026-11-29):
# - carDamage is front, rear, left, right, then their sum. A front hit that brought out the
#   meatball read 82; a wreck that left the car without power read 633. The sum is left out so
#   one zone is measured.
# - suspensionDamage is a 0-1 fraction per corner (FL, FR, RL, RR).
ACC_CAR_DAMAGE = CarDamageScale(destroyed=600.0, zones=4)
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

@dataclass(frozen=True)
class AccPenalty:
    """What an ACC_PENALTY_TYPE code means."""

    kind: PenaltyKind | str
    infringement: str
    category: PenaltyCategory
    stop_go_s: int | None = None


ACC_PENALTIES: dict[int, AccPenalty] = {
    1: AccPenalty(PenaltyKind.DRIVE_THROUGH, "track_limits_cutting", PenaltyCategory.PENALTY),
    2: AccPenalty(PenaltyKind.STOP_GO, "track_limits_cutting", PenaltyCategory.PENALTY, 10),
    3: AccPenalty(PenaltyKind.STOP_GO, "track_limits_cutting", PenaltyCategory.PENALTY, 20),
    4: AccPenalty(PenaltyKind.STOP_GO, "track_limits_cutting", PenaltyCategory.PENALTY, 30),
    5: AccPenalty(PenaltyKind.DISQUALIFIED, "track_limits_cutting", PenaltyCategory.DISQUALIFICATION),
    6: AccPenalty("best_lap_time_removed", "track_limits_cutting", PenaltyCategory.LAP_INVALIDATED),
    7: AccPenalty(PenaltyKind.DRIVE_THROUGH, "pit_lane_speeding", PenaltyCategory.PENALTY),
    8: AccPenalty(PenaltyKind.STOP_GO, "pit_lane_speeding", PenaltyCategory.PENALTY, 10),
    9: AccPenalty(PenaltyKind.STOP_GO, "pit_lane_speeding", PenaltyCategory.PENALTY, 20),
    10: AccPenalty(PenaltyKind.STOP_GO, "pit_lane_speeding", PenaltyCategory.PENALTY, 30),
    11: AccPenalty(PenaltyKind.DISQUALIFIED, "pit_lane_speeding", PenaltyCategory.DISQUALIFICATION),
    12: AccPenalty("best_lap_time_removed", "pit_lane_speeding", PenaltyCategory.LAP_INVALIDATED),
    13: AccPenalty(PenaltyKind.DISQUALIFIED, "ignored_mandatory_pit_stop", PenaltyCategory.DISQUALIFICATION),
    14: AccPenalty("post_race_time_penalty", "post_race_time", PenaltyCategory.PENALTY),
    15: AccPenalty(PenaltyKind.DISQUALIFIED, "trolling", PenaltyCategory.DISQUALIFICATION),
    16: AccPenalty(PenaltyKind.DISQUALIFIED, "pit_entry_violation", PenaltyCategory.DISQUALIFICATION),
    17: AccPenalty(PenaltyKind.DISQUALIFIED, "pit_exit_violation", PenaltyCategory.DISQUALIFICATION),
    18: AccPenalty(PenaltyKind.DISQUALIFIED, "wrong_way_driving", PenaltyCategory.DISQUALIFICATION),
    19: AccPenalty(PenaltyKind.DRIVE_THROUGH, "ignored_driver_stint", PenaltyCategory.PENALTY),
    20: AccPenalty(PenaltyKind.DISQUALIFIED, "ignored_driver_stint", PenaltyCategory.DISQUALIFICATION),
    21: AccPenalty(PenaltyKind.DISQUALIFIED, "exceeded_driver_stint_limit", PenaltyCategory.DISQUALIFICATION),
}


def describe_acc_penalty(code: int, penalty_time_s: float) -> dict[str, Any]:
    """``penalty_issued`` arguments for an ACC_PENALTY_TYPE code."""
    pen = ACC_PENALTIES.get(code, AccPenalty(f"unknown_{code}", "unknown", PenaltyCategory.OTHER))
    out: dict[str, Any] = {
        "penalty": pen.kind,
        "infringement": pen.infringement,
        "category": pen.category,
        "penalty_type": int(code),
    }
    infr = pen.infringement.replace("_", " ")
    if pen.stop_go_s is not None:
        out["stop_go_seconds"] = pen.stop_go_s
        summary = f"{pen.stop_go_s} second stop-and-go penalty for {infr}"
    elif pen.kind == "post_race_time_penalty" and penalty_time_s > 0:
        out["penalty_seconds"] = round(float(penalty_time_s), 1)
        summary = f"{out['penalty_seconds']:g} second post-race time penalty"
    elif pen.category == PenaltyCategory.DISQUALIFICATION:
        summary = f"Disqualified for {infr}"
    else:
        summary = f"{pen.kind.replace('_', ' ').capitalize()} for {infr}"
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
    process_names: ClassVar[tuple[str, ...]] = ("ac2-win64-shipping.exe",)
    structs: Mapping[str, type] = field(default_factory=lambda: dict(ACC_STRUCTS))
    session_types: Mapping[int, SessionType] = field(default_factory=lambda: dict(ACC_SESSION_TYPES))
    flags: Mapping[int, FlagType] = field(default_factory=lambda: dict(ACC_FLAGS))
    car_damage: CarDamageScale = ACC_CAR_DAMAGE
    brake_bias_file: Path | None = None  # None -> acc_brake_bias.yaml next to this module
    broadcast: bool = False  # also decode the UDP broadcasting channels (udp.*)

    def with_broadcast(self, enabled: bool = True) -> AccSpec:
        return replace(self, broadcast=enabled)

    def extension(self) -> TransportExtension | None:
        return None if self.broadcast else AccBroadcastExtension(self)

    def player_coordinates(self, view: AcView, axis: int) -> float | None:
        """ACC lists every car's position; the player's is the slot whose carID is playerCarID."""
        g = view.graphics
        if g is None:
            return None
        for i in range(max(0, min(int(g.activeCars), len(g.carID)))):
            if g.carID[i] == g.playerCarID:
                return round(float(g.carCoordinates[i][axis]), 1)
        return None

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
        ]
        if self.broadcast:
            out.append(BroadcastOverride())
        return out

    def cumulative_split(self, last_sector_ms: int | None, split_ms: int | None) -> int | None:
        """ACC reports lastSectorTime as the cumulative split from the start of the lap already."""
        return last_sector_ms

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
            served = ACC_PENALTIES.get(prev_code)
            if served is not None and served.kind in (PenaltyKind.DRIVE_THROUGH, PenaltyKind.STOP_GO):
                drive_through = served.kind == PenaltyKind.DRIVE_THROUGH
                return [penalty_served(ts, drive_through=drive_through, penalty_type=prev_code)]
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
