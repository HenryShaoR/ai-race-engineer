"""Canonical game-agnostic telemetry and event models."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Any, NamedTuple, get_type_hints

from racing.common.serde import Serde
from racing.common.units import CORNERS


class Provenance(str, Enum):
    """Origin and availability of a canonical field."""

    NATIVE = "native"
    DERIVED = "derived"
    UNAVAILABLE = "unavailable"


class DomainName(str, Enum):
    """Canonical telemetry domains persisted in current_state."""

    SESSION = "session"
    STANDINGS = "standings"
    OWN_CAR = "own_car"
    FUEL = "fuel"
    TYRES = "tyres"
    WEATHER = "weather"
    FLAGS = "flags"


class SessionType(str, Enum):
    """Normalised racing session type."""

    PRACTICE = "practice"
    QUALIFYING = "qualifying"
    RACE = "race"
    UNKNOWN = "unknown"


class FlagType(str, Enum):
    """Normalised track or sector flag state."""

    NONE = "none"
    GREEN = "green"
    YELLOW = "yellow"
    DOUBLE_YELLOW = "double_yellow"
    BLUE = "blue"
    RED = "red"
    CHEQUERED = "chequered"
    WHITE = "white"  # last lap (ACC) / slow vehicle ahead (series-dependent)
    BLACK = "black"  # disqualified / called in
    ORANGE = "orange"  # black-and-orange "meatball": mechanical damage, pit required
    PENALTY = "penalty"  # black-and-white: unsportsmanlike warning / penalty pending


class SafetyCarStatus(str, Enum):
    """Normalised safety car deployment state."""

    NONE = "none"
    VIRTUAL = "vsc"
    FULL = "sc"
    FORMATION = "formation"


@dataclass
class SessionState(Serde):
    """Active session metadata."""

    game_id: str
    session_uid: str
    session_type: SessionType = SessionType.UNKNOWN
    track_name: str | None = None
    total_laps: int | None = None
    session_time_left_s: float | None = None
    track_length_m: float | None = None
    # Timed races: laps still raced after the clock reaches zero (AMS2 "+N laps").
    additional_laps: int | None = None
    # The rules the session runs under when that differs from game_id (F1 26 running the
    # 2025 regulations reports "f1_25"); None means game_id's own rules.
    ruleset: str | None = None


@dataclass
class DriverStanding(Serde):
    """Timing and position summary for a single car in the session."""

    car_index: int
    driver_name: str | None
    position: int
    current_lap: int
    lap_distance_m: float | None = None
    last_lap_ms: int | None = None
    best_lap_ms: int | None = None
    gap_to_leader_s: float | None = None
    gap_to_car_ahead_s: float | None = None
    in_pits: bool = False
    tyre_compound: str | None = None
    pit_stops: int | None = None
    sector: int | None = None
    # The car's best time in each sector this session, where the game reports it (F1).
    best_sectors_ms: tuple[int | None, int | None, int | None] | None = None


@dataclass
class StandingsState(Serde):
    """Order and timing entries for all classified cars."""

    player_car_index: int | None = None
    entries: list[DriverStanding] = field(default_factory=list)


@dataclass
class TyreCorner(Serde):
    """Telemetry for a single tyre corner."""

    wear_pct: float | None = None
    surface_temp_c: float | None = None
    inner_temp_c: float | None = None
    pressure_psi: float | None = None
    brake_temp_c: float | None = None
    brake_pad_mm: float | None = None
    # Games where one tyre can be changed on its own report each corner's compound (AMS2, rF2, LMU).
    compound: str | None = None


def combine_compounds(fl: str | None, fr: str | None, rl: str | None, rr: str | None) -> str | None:
    """The car's compound from its four corners: the shared name, "Front/Rear" when each axle has
    one, otherwise every corner ("FL Soft, FR Medium, RL Hard, RR Wet"). Unknown corners are ignored
    while the known ones agree."""
    corners = (fl, fr, rl, rr)
    known = {c for c in corners if c}
    if len(known) <= 1:
        return next(iter(known), None)
    if fl and fl == fr and rl and rl == rr:
        return f"{fl}/{rl}"
    return ", ".join(f"{name.upper()} {c or '?'}" for name, c in zip(("fl", "fr", "rl", "rr"), corners, strict=True))


class CornerWear(NamedTuple):
    corner: str
    wear_pct: float


@dataclass
class TyresState(Serde):
    """Four-corner tyre state and compound metadata."""

    compound: str | None = None
    visual_compound: str | None = None
    age_laps: int | None = None
    fl: TyreCorner = field(default_factory=TyreCorner)
    fr: TyreCorner = field(default_factory=TyreCorner)
    rl: TyreCorner = field(default_factory=TyreCorner)
    rr: TyreCorner = field(default_factory=TyreCorner)

    def most_worn(self) -> CornerWear | None:
        """The corner with the highest wear_pct and its wear, or None when no corner reports wear."""
        wears = {c: w for c in CORNERS if (w := getattr(self, c).wear_pct) is not None}
        if not wears:
            return None
        corner = max(wears, key=wears.__getitem__)
        return CornerWear(corner, wears[corner])


@dataclass
class FuelState(Serde):
    """Fuel load, estimated range in laps, and race finish margin."""

    fuel_in_tank_kg: float | None = None
    fuel_capacity_kg: float | None = None
    fuel_remaining_laps: float | None = None
    fuel_margin_laps: float | None = None
    # Le Mans Ultimate: virtual energy remaining, % of the stint allowance (often the binding
    # limit before fuel for hybrid classes).
    virtual_energy_pct: float | None = None


@dataclass
class OwnCarState(Serde):
    """Player car status, speed, lap progress, and damage."""

    position: int | None = None
    current_lap: int | None = None
    current_lap_time_ms: int | None = None
    last_lap_time_ms: int | None = None
    best_lap_time_ms: int | None = None
    sector: int | None = None
    sector1_time_ms: int | None = None
    sector2_time_ms: int | None = None
    current_lap_invalid: bool | None = None
    # Verdict on the lap just completed, when the source can only settle it at the line
    # (None = use current_lap_invalid from the frame before the line).
    last_lap_invalid: bool | None = None
    lap_distance_m: float | None = None
    # Where the car is on the ground, in metres (height left out), for drawing the track. Plotted
    # with x to the right and z downward the track is not mirrored: checked against recordings for
    # F1 25/26, AC, ACC (as the games report it) and rF2/LMU (x negated); AMS2 is unchecked.
    world_x: float | None = None
    world_z: float | None = None
    speed_kph: float | None = None
    gear: int | None = None
    rpm: int | None = None
    throttle_pct: float | None = None  # pedal input the car receives, 0-100
    brake_pct: float | None = None  # 0-100
    steer_pct: float | None = None  # steering input, -100 full left to 100 full right
    drs_allowed: bool | None = None
    drs_active: bool | None = None
    in_pits: bool | None = None
    pit_limiter: bool | None = None
    ers_deploy_mode: str | None = None
    ers_store_energy_j: float | None = None
    ers_max_store_energy_j: float | None = None
    ers_harvested_mguk_j: float | None = None
    ers_harvested_mguh_j: float | None = None
    ers_deployed_this_lap_j: float | None = None
    ers_max_deploy_per_lap_j: float | None = None
    ers_harvest_limit_per_lap_j: float | None = None
    overtake_available: bool | None = None
    overtake_active: bool | None = None
    regulations_2026: bool | None = None
    wing_damage_fl_pct: float | None = None
    wing_damage_fr_pct: float | None = None
    # Damage the games share (0-100; None where the game does not report that area).
    aero_damage_pct: float | None = None  # worst aero or body damage
    engine_damage_pct: float | None = None
    suspension_damage_pct: float | None = None  # worst corner
    part_detached: bool | None = None
    engine_overheating: bool | None = None
    brake_bias_pct: float | None = None  # front share of braking force, %
    tc_level: int | None = None  # traction control setting (0 = off)
    abs_level: int | None = None  # ABS setting (0 = off)
    engine_map: str | None = None  # human-readable engine map / fuel mix
    mandatory_pit_done: bool | None = None


@dataclass
class WeatherState(Serde):
    """Track and ambient weather conditions."""

    air_temp_c: float | None = None
    track_temp_c: float | None = None
    weather_condition: str | None = None
    rain_pct: float | None = None  # rain falling now, 0-100
    rain_chance_pct: float | None = None  # forecast chance of rain (F1)
    track_grip: str | None = None


@dataclass
class MarshalZone(Serde):
    """Single marshal zone segment around the circuit (start_frac in [0.0, 1.0))."""

    start_frac: float
    flag: FlagType = FlagType.NONE


@dataclass
class FlagsState(Serde):
    """Track-wide flags, sector flags, safety car state, and marshal zones."""

    flag: FlagType = FlagType.NONE
    safety_car: SafetyCarStatus = SafetyCarStatus.NONE
    # The safety car (or VSC) comes in at the end of this lap ("safety car in this lap").
    safety_car_ending: bool = False
    sector_flags: tuple[FlagType, FlagType, FlagType] = (
        FlagType.NONE,
        FlagType.NONE,
        FlagType.NONE,
    )
    marshal_zones: list[MarshalZone] = field(default_factory=list)


class NativeCode(str, Enum):
    """Game-neutral codes for discrete events a decoder reports.

    Decoders translate their game's own signals (F1 event packets, penalty counters, ...)
    into these, so rules and sinks never see a game's native vocabulary.
    """

    SESSION_STARTED = "session_started"
    SESSION_ENDED = "session_ended"
    START_LIGHTS = "start_lights"
    LIGHTS_OUT = "lights_out"
    CHEQUERED_FLAG = "chequered_flag"
    RED_FLAG = "red_flag"
    SAFETY_CAR = "safety_car"
    FASTEST_LAP = "fastest_lap"
    RACE_WINNER = "race_winner"
    RETIREMENT = "retirement"
    COLLISION = "collision"
    OVERTAKE = "overtake"
    SPEED_TRAP = "speed_trap"
    FLASHBACK = "flashback"
    PENALTY_ISSUED = "penalty_issued"
    DRIVE_THROUGH_SERVED = "drive_through_served"
    STOP_GO_SERVED = "stop_go_served"
    DRS_ENABLED = "drs_enabled"
    DRS_DISABLED = "drs_disabled"
    OVERTAKE_MODE_ENABLED = "overtake_mode_enabled"
    OVERTAKE_MODE_DISABLED = "overtake_mode_disabled"
    PARTIAL_STRAIGHT_MODE_STARTED = "partial_straight_mode_started"
    PARTIAL_STRAIGHT_MODE_ENDED = "partial_straight_mode_ended"


@dataclass
class NativeEvent(Serde):
    """Discrete one-shot event emitted directly by a game transport."""

    code: NativeCode
    timestamp_s: float
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class RewindInfo(Serde):
    """Metadata describing a detected simulation rewind / flashback."""

    from_game_time_s: float
    to_game_time_s: float
    to_frame_id: int | None = None
    source: str = "native_event"


@dataclass
class CanonicalFrame(Serde):
    """Single normalised sampler tick containing all domains and provenance."""

    timestamp_s: float
    session: SessionState | None = None
    standings: StandingsState | None = None
    own_car: OwnCarState | None = None
    fuel: FuelState | None = None
    tyres: TyresState | None = None
    weather: WeatherState | None = None
    flags: FlagsState | None = None
    native_events: list[NativeEvent] = field(default_factory=list)
    freshness: dict[str, float] = field(default_factory=dict)
    provenance: dict[str, Provenance] = field(default_factory=dict)
    game_time_s: float | None = None
    rewind: RewindInfo | None = None

    def field_provenance(self, field_path: str) -> Provenance:
        """Return explicit provenance for a canonical field, defaulting to unavailable."""
        return self.provenance.get(field_path, Provenance.UNAVAILABLE)


# Frame attributes that hold a domain; each domain's leaf fields are canonical fields.
DOMAINS = ("session", "standings", "own_car", "fuel", "tyres", "weather", "flags")


def _leaf_paths(prefix: str, cls: type) -> list[str]:
    hints = get_type_hints(cls)
    out = []
    for f in fields(cls):
        hint = hints[f.name]
        if isinstance(hint, type) and is_dataclass(hint):
            out += _leaf_paths(f"{prefix}.{f.name}", hint)  # nested record, e.g. tyres.fl
        else:
            out.append(f"{prefix}.{f.name}")
    return out


def _canonical_field_paths() -> tuple[str, ...]:
    hints = get_type_hints(CanonicalFrame)
    out: list[str] = []
    for domain in DOMAINS:
        (cls,) = [a for a in hints[domain].__args__ if a is not type(None)]
        out += _leaf_paths(domain, cls)
    return tuple(out)


# Every canonical field path ("own_car.speed_kph", "tyres.fl.wear_pct", ...); a decoder's
# capabilities give each one a provenance.
CANONICAL_FIELDS: tuple[str, ...] = _canonical_field_paths()
