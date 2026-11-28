"""Canonical game-agnostic telemetry and event models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from racing.common.serde import Serde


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
    speed_kph: float | None = None
    gear: int | None = None
    rpm: int | None = None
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
    rain_pct: float | None = None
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


@dataclass
class EventRecord(Serde):
    """Persisted event emitted by EventSink and consumed via EventFeed."""

    id: int | None
    session_id: int
    type: str
    priority: int
    lap: int | None
    created_at: float
    valid_until: float | None = None
    dedupe_key: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    critical: bool = False

    def is_expired(self, now_s: float) -> bool:
        """Return True if the event carries a valid_until deadline that has elapsed."""
        return self.valid_until is not None and now_s > self.valid_until


@dataclass
class ToolResult(Serde):
    """Standardised semantic response returned by every harness tool."""

    available: bool
    data: dict[str, Any] | None = None
    reason: str | None = None
    data_age: float | None = None

    @classmethod
    def ok(cls, data: dict[str, Any], data_age: float | None = None) -> ToolResult:
        return cls(available=True, data=data, reason=None, data_age=data_age)

    @classmethod
    def unavailable(cls, reason: str, data_age: float | None = None) -> ToolResult:
        return cls(available=False, data=None, reason=reason, data_age=data_age)


@dataclass
class ConversationTurnRecord(Serde):
    """Persisted driver/engineer radio turn stored in the conversation_turns table."""

    id: int | None
    session_id: int | None
    created_at: float
    lap: int | None = None
    turn_kind: str = "driver"
    provider: str | None = None
    model: str | None = None
    text_in: str | None = None
    text_out: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    latency_ms: dict[str, float] = field(default_factory=dict)


