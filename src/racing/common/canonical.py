"""Canonical game-agnostic telemetry and event models."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from enum import Enum
from typing import Any, Mapping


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


def _serialize_value(value: Any) -> Any:
    """Convert dataclasses, enums, and nested containers into JSON-safe primitives."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _serialize_value(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    return value


def _optional_model(cls: type[Any], data: Mapping[str, Any] | None) -> Any:
    return cls.from_dict(data) if data is not None else None


@dataclass
class SessionState:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionState:
        return cls(
            game_id=str(data["game_id"]),
            session_uid=str(data["session_uid"]),
            session_type=SessionType(data.get("session_type", SessionType.UNKNOWN)),
            track_name=data.get("track_name"),
            total_laps=data.get("total_laps"),
            session_time_left_s=data.get("session_time_left_s"),
            track_length_m=data.get("track_length_m"),
            additional_laps=data.get("additional_laps"),
        )


@dataclass
class DriverStanding:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriverStanding:
        return cls(
            car_index=int(data["car_index"]),
            driver_name=data.get("driver_name"),
            position=int(data["position"]),
            current_lap=int(data["current_lap"]),
            lap_distance_m=data.get("lap_distance_m"),
            last_lap_ms=data.get("last_lap_ms"),
            best_lap_ms=data.get("best_lap_ms"),
            gap_to_leader_s=data.get("gap_to_leader_s"),
            gap_to_car_ahead_s=data.get("gap_to_car_ahead_s"),
            in_pits=bool(data.get("in_pits", False)),
            tyre_compound=data.get("tyre_compound"),
            pit_stops=data.get("pit_stops"),
            sector=int(data["sector"]) if data.get("sector") is not None else None,
        )


@dataclass
class StandingsState:
    """Order and timing entries for all classified cars."""

    player_car_index: int | None = None
    entries: list[DriverStanding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StandingsState:
        return cls(
            player_car_index=data.get("player_car_index"),
            entries=[DriverStanding.from_dict(item) for item in data.get("entries", [])],
        )


@dataclass
class TyreCorner:
    """Telemetry for a single tyre corner."""

    wear_pct: float | None = None
    surface_temp_c: float | None = None
    inner_temp_c: float | None = None
    pressure_psi: float | None = None
    brake_temp_c: float | None = None
    brake_pad_mm: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TyreCorner:
        return cls(
            wear_pct=data.get("wear_pct"),
            surface_temp_c=data.get("surface_temp_c"),
            inner_temp_c=data.get("inner_temp_c"),
            pressure_psi=data.get("pressure_psi"),
            brake_temp_c=data.get("brake_temp_c"),
            brake_pad_mm=data.get("brake_pad_mm"),
        )


@dataclass
class TyresState:
    """Four-corner tyre state and compound metadata."""

    compound: str | None = None
    visual_compound: str | None = None
    age_laps: int | None = None
    fl: TyreCorner = field(default_factory=TyreCorner)
    fr: TyreCorner = field(default_factory=TyreCorner)
    rl: TyreCorner = field(default_factory=TyreCorner)
    rr: TyreCorner = field(default_factory=TyreCorner)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TyresState:
        return cls(
            compound=data.get("compound"),
            visual_compound=data.get("visual_compound"),
            age_laps=data.get("age_laps"),
            fl=TyreCorner.from_dict(data.get("fl", {})),
            fr=TyreCorner.from_dict(data.get("fr", {})),
            rl=TyreCorner.from_dict(data.get("rl", {})),
            rr=TyreCorner.from_dict(data.get("rr", {})),
        )


@dataclass
class FuelState:
    """Fuel load, estimated range in laps, and race finish margin."""

    fuel_in_tank_kg: float | None = None
    fuel_capacity_kg: float | None = None
    fuel_remaining_laps: float | None = None
    fuel_margin_laps: float | None = None
    # Le Mans Ultimate: virtual energy remaining, % of the stint allowance (often the binding
    # limit before fuel for hybrid classes).
    virtual_energy_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FuelState:
        return cls(
            fuel_in_tank_kg=data.get("fuel_in_tank_kg"),
            fuel_capacity_kg=data.get("fuel_capacity_kg"),
            fuel_remaining_laps=data.get("fuel_remaining_laps"),
            fuel_margin_laps=data.get("fuel_margin_laps"),
            virtual_energy_pct=data.get("virtual_energy_pct"),
        )


@dataclass
class OwnCarState:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OwnCarState:
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


@dataclass
class WeatherState:
    """Track and ambient weather conditions."""

    air_temp_c: float | None = None
    track_temp_c: float | None = None
    weather_condition: str | None = None
    rain_pct: float | None = None
    track_grip: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WeatherState:
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


@dataclass
class MarshalZone:
    """Single marshal zone segment around the circuit (start_frac in [0.0, 1.0))."""

    start_frac: float
    flag: FlagType = FlagType.NONE

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MarshalZone:
        return cls(
            start_frac=float(data.get("start_frac", 0.0)),
            flag=FlagType(data.get("flag", FlagType.NONE)),
        )


@dataclass
class FlagsState:
    """Track-wide flags, sector flags, safety car state, and marshal zones."""

    flag: FlagType = FlagType.NONE
    safety_car: SafetyCarStatus = SafetyCarStatus.NONE
    sector_flags: tuple[FlagType, FlagType, FlagType] = (
        FlagType.NONE,
        FlagType.NONE,
        FlagType.NONE,
    )
    marshal_zones: list[MarshalZone] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FlagsState:
        raw_sectors = data.get("sector_flags", [])
        sectors = tuple(FlagType(item) for item in raw_sectors[:3])
        while len(sectors) < 3:
            sectors = (*sectors, FlagType.NONE)
        raw_zones = data.get("marshal_zones", [])
        zones = [
            MarshalZone.from_dict(item)
            for item in raw_zones
            if isinstance(item, Mapping)
        ]
        return cls(
            flag=FlagType(data.get("flag", FlagType.NONE)),
            safety_car=SafetyCarStatus(data.get("safety_car", SafetyCarStatus.NONE)),
            sector_flags=sectors,  # type: ignore[arg-type]
            marshal_zones=zones,
        )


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
class NativeEvent:
    """Discrete one-shot event emitted directly by a game transport."""

    code: NativeCode
    timestamp_s: float
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NativeEvent:
        return cls(
            code=NativeCode(data["code"]),
            timestamp_s=float(data["timestamp_s"]),
            payload=dict(data.get("payload", {})),
        )


@dataclass
class RewindInfo:
    """Metadata describing a detected simulation rewind / flashback."""

    from_game_time_s: float
    to_game_time_s: float
    to_frame_id: int | None = None
    source: str = "native_event"

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RewindInfo:
        return cls(
            from_game_time_s=float(data["from_game_time_s"]),
            to_game_time_s=float(data["to_game_time_s"]),
            to_frame_id=(
                int(data["to_frame_id"]) if data.get("to_frame_id") is not None else None
            ),
            source=str(data.get("source", "native_event")),
        )


@dataclass
class CanonicalFrame:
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
    extras: dict[str, Any] = field(default_factory=dict)
    game_time_s: float | None = None
    rewind: RewindInfo | None = None

    def field_provenance(self, field_path: str) -> Provenance:
        """Return explicit provenance for a canonical field, defaulting to unavailable."""
        return self.provenance.get(field_path, Provenance.UNAVAILABLE)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanonicalFrame:
        return cls(
            timestamp_s=float(data["timestamp_s"]),
            session=_optional_model(SessionState, data.get("session")),
            standings=_optional_model(StandingsState, data.get("standings")),
            own_car=_optional_model(OwnCarState, data.get("own_car")),
            fuel=_optional_model(FuelState, data.get("fuel")),
            tyres=_optional_model(TyresState, data.get("tyres")),
            weather=_optional_model(WeatherState, data.get("weather")),
            flags=_optional_model(FlagsState, data.get("flags")),
            native_events=[
                NativeEvent.from_dict(item) for item in data.get("native_events", [])
            ],
            freshness={str(k): float(v) for k, v in data.get("freshness", {}).items()},
            provenance={
                str(k): Provenance(v) for k, v in data.get("provenance", {}).items()
            },
            extras=dict(data.get("extras", {})),
            game_time_s=(
                float(data["game_time_s"]) if data.get("game_time_s") is not None else None
            ),
            rewind=_optional_model(RewindInfo, data.get("rewind")),
        )


@dataclass
class EventRecord:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EventRecord:
        return cls(
            id=data.get("id"),
            session_id=int(data["session_id"]),
            type=str(data["type"]),
            priority=int(data["priority"]),
            lap=data.get("lap"),
            created_at=float(data["created_at"]),
            valid_until=data.get("valid_until"),
            dedupe_key=data.get("dedupe_key"),
            payload=dict(data.get("payload", {})),
            critical=bool(data.get("critical", False)),
        )


@dataclass
class ToolResult:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolResult:
        return cls(
            available=bool(data["available"]),
            data=dict(data["data"]) if data.get("data") is not None else None,
            reason=data.get("reason"),
            data_age=data.get("data_age"),
        )


@dataclass
class ConversationTurnRecord:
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

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConversationTurnRecord:
        return cls(
            id=int(data["id"]) if data.get("id") is not None else None,
            session_id=(
                int(data["session_id"]) if data.get("session_id") is not None else None
            ),
            created_at=float(data["created_at"]),
            lap=int(data["lap"]) if data.get("lap") is not None else None,
            turn_kind=str(data.get("turn_kind", "driver")),
            provider=data.get("provider"),
            model=data.get("model"),
            text_in=data.get("text_in"),
            text_out=data.get("text_out"),
            tool_calls=list(data.get("tool_calls", [])),
            cancelled=bool(data.get("cancelled", False)),
            latency_ms=dict(data.get("latency_ms", {})),
        )
