"""Event catalog, mandatory rules, and session subscription presets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from racing.common.canonical import Provenance, SessionType


@dataclass(frozen=True)
class EventTypeSpec:
    """Metadata and subscription defaults for a single canonical event type."""

    event_type: str
    description: str
    priority: int
    critical: bool
    mutable: bool
    default_subscribed: dict[SessionType, bool]
    required_capabilities: tuple[str, ...]
    default_ttl_s: float | None


def _session_defaults(
    *,
    race: bool,
    qualifying: bool,
    practice: bool,
    unknown: bool | None = None,
) -> dict[SessionType, bool]:
    return {
        SessionType.RACE: race,
        SessionType.QUALIFYING: qualifying,
        SessionType.PRACTICE: practice,
        SessionType.UNKNOWN: race if unknown is None else unknown,
    }


MANDATORY_EVENT_TYPES: frozenset[str] = frozenset(
    {"red_flag", "race_finished", "telemetry_lost", "black_flag"}
)


EVENT_CATALOG: dict[str, EventTypeSpec] = {
    "red_flag": EventTypeSpec(
        event_type="red_flag",
        description="Session halted under red flag.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
    ),
    "race_finished": EventTypeSpec(
        event_type="race_finished",
        description="Chequered flag shown and session completed.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=60.0,
    ),
    "telemetry_lost": EventTypeSpec(
        event_type="telemetry_lost",
        description="Sampler heartbeat went stale or telemetry stream stopped.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=(),
        default_ttl_s=20.0,
    ),
    "yellow_flag": EventTypeSpec(
        event_type="yellow_flag",
        description="Track or sector yellow flag hazard.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=15.0,
    ),
    "green_flag": EventTypeSpec(
        event_type="green_flag",
        description="Track returned to green flag conditions.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=10.0,
    ),
    "blue_flag": EventTypeSpec(
        event_type="blue_flag",
        description="Blue flag shown to the player: faster car approaching to lap you, let it by.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=10.0,
    ),
    "last_lap": EventTypeSpec(
        event_type="last_lap",
        description="White flag: the player has started the final lap.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=20.0,
    ),
    "black_flag": EventTypeSpec(
        event_type="black_flag",
        description="Black flag: player disqualified or called to the pits.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
    ),
    "orange_flag": EventTypeSpec(
        event_type="orange_flag",
        description="Black-and-orange (meatball) flag: mechanical problem, pit to repair.",
        priority=1,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
    ),
    "safety_car": EventTypeSpec(
        event_type="safety_car",
        description="Safety car or virtual safety car deployed or ending.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("flags.safety_car",),
        default_ttl_s=30.0,
    ),
    "low_fuel": EventTypeSpec(
        event_type="low_fuel",
        description="Remaining fuel crossed a preset low-lap threshold.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("fuel.fuel_in_tank_kg",),
        default_ttl_s=45.0,
    ),
    "tyre_wear_warning": EventTypeSpec(
        event_type="tyre_wear_warning",
        description="Tyre wear crossed a critical threshold or rapid drop detected.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("tyres.fl.wear_pct",),
        default_ttl_s=45.0,
    ),
    "car_damage": EventTypeSpec(
        event_type="car_damage",
        description="New aerodynamic or mechanical damage detected on player car.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("own_car.wing_damage_fl_pct",),
        default_ttl_s=25.0,
    ),
    "weather_change": EventTypeSpec(
        event_type="weather_change",
        description="Significant change in rain or track conditions.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("weather.weather_condition",),
        default_ttl_s=60.0,
    ),
    "penalty_issued": EventTypeSpec(
        event_type="penalty_issued",
        description="Time or track-limits penalty issued to player car.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("session.session_type",),
        default_ttl_s=30.0,
    ),
    "penalty_served": EventTypeSpec(
        event_type="penalty_served",
        description="Player served a drive-through or stop-and-go penalty.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("session.session_type",),
        default_ttl_s=30.0,
    ),
    "drs_state_changed": EventTypeSpec(
        event_type="drs_state_changed",
        description="DRS enabled or disabled by race control.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.drs_allowed",),
        default_ttl_s=15.0,
    ),
    "flashback": EventTypeSpec(
        event_type="flashback",
        description="Simulation timeline rewound via flashback.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=(),
        default_ttl_s=15.0,
    ),
    "lap_completed": EventTypeSpec(
        event_type="lap_completed",
        description="Player completed a lap with lap time, optional sectors, and position change.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("own_car.current_lap",),
        default_ttl_s=30.0,
    ),
    "position_changed": EventTypeSpec(
        event_type="position_changed",
        description="Player race or qualifying leaderboard position changed.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("own_car.position",),
        default_ttl_s=20.0,
    ),
    "pit_entry": EventTypeSpec(
        event_type="pit_entry",
        description="Player entered the pit lane.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.in_pits",),
        default_ttl_s=25.0,
    ),
    "pit_exit": EventTypeSpec(
        event_type="pit_exit",
        description="Player exited the pit lane with updated tyres, position, and strategy context.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.in_pits",),
        default_ttl_s=30.0,
    ),
}


DEFAULT_PRESETS: dict[SessionType, dict[str, bool]] = {
    session_type: {
        event_type: spec.default_subscribed[session_type]
        for event_type, spec in EVENT_CATALOG.items()
    }
    for session_type in SessionType
}


def get_preset_for_session(session_type: SessionType) -> dict[str, bool]:
    """Return a copy of the default subscription map for the given session type."""
    return dict(DEFAULT_PRESETS.get(session_type, DEFAULT_PRESETS[SessionType.UNKNOWN]))


def is_mandatory(event_type: str) -> bool:
    """Return True if an event type cannot be unsubscribed or permanently muted."""
    spec = EVENT_CATALOG.get(event_type)
    if spec is not None:
        return not spec.mutable
    return event_type in MANDATORY_EVENT_TYPES


def filter_supported_events(
    capabilities: Mapping[str, Provenance],
) -> list[EventTypeSpec]:
    """Return event specs whose required canonical fields are available for the session."""
    supported: list[EventTypeSpec] = []
    for spec in EVENT_CATALOG.values():
        if all(
            capabilities.get(field_path, Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE
            for field_path in spec.required_capabilities
        ):
            supported.append(spec)
    return supported
