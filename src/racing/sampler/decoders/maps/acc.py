"""Assetto Corsa Competizione shared-memory decoder: AC's map with ACC additions and removals.

Verified against ACC 1.7 (sm 1.9). Differences from AC seen in the recordings:
- tyreWear, tyreTempI/M/O and static.trackSPlineLength are always 0 -> wear, surface temperature,
  track length and lap distance are unavailable.
- graphics.isValidLap stays 1 even when the lap time is deleted -> lap validity unavailable
  (comes later from the UDP broadcast API).
- physics.brakeBias is reported with a per-car offset -> unavailable until verified per car.
- The player's own flag never shows yellow; yellows come from GlobalYellow / GlobalYellow1..3.
- graphics.lastSectorTime is the cumulative split (AC: the sector's own time).
- Extra data: TC/ABS/engine map levels, brake pad life, rain intensity, track grip, sessionIndex.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from racing.common.canonical import FlagsState, FlagType, SessionType
from racing.sampler.decoders.field_map import FieldSpec
from racing.sampler.decoders.maps.ac import AC_FLAGS, AC_SESSION_TYPES, CORNERS, AcSpec
from racing.sampler.decoders.maps.ac_structs import ACC_STRUCTS, wstr

ACC_SESSION_TYPES: dict[int, SessionType] = {
    **AC_SESSION_TYPES,
    3: SessionType.PRACTICE,  # hotlap
    4: SessionType.PRACTICE,  # hotstint
    5: SessionType.QUALIFYING,  # superpole
}

ACC_FLAGS: dict[int, FlagType] = {**AC_FLAGS, 7: FlagType.GREEN, 8: FlagType.ORANGE}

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
        "own_car.brake_bias_pct",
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

    def native_override_fields(self) -> tuple[str, ...]:
        base = tuple(f for f in super().native_override_fields() if f != "own_car.lap_distance_m")
        return (*base, "flags.sector_flags")

    def lap_distance_m(self, graphics: Any, static: Any | None) -> float | None:
        return None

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
            return FlagType.RED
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

    def apply_flags(self, graphics: Any, flags: FlagsState) -> None:
        flags.flag = self.resolve_flag(graphics)
        clear = FlagType.GREEN if graphics.GlobalGreen else FlagType.NONE
        flags.sector_flags = tuple(  # type: ignore[assignment]
            FlagType.YELLOW if y else clear
            for y in (graphics.GlobalYellow1, graphics.GlobalYellow2, graphics.GlobalYellow3)
        )


ACC_SPEC = AccSpec()
