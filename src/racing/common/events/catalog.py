"""Event catalog, mandatory rules, and session subscription presets."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from racing.common.canonical import FlagType, Provenance, SessionType


class EventType(StrEnum):
    """Every canonical event type the sampler can emit."""

    RED_FLAG = "red_flag"
    RACE_FINISHED = "race_finished"
    TELEMETRY_LOST = "telemetry_lost"
    YELLOW_FLAG = "yellow_flag"
    GREEN_FLAG = "green_flag"
    BLUE_FLAG = "blue_flag"
    LAST_LAP = "last_lap"
    BLACK_FLAG = "black_flag"
    ORANGE_FLAG = "orange_flag"
    SAFETY_CAR = "safety_car"
    LOW_FUEL = "low_fuel"
    TYRE_WEAR_WARNING = "tyre_wear_warning"
    CAR_DAMAGE = "car_damage"
    WEATHER_CHANGE = "weather_change"
    PENALTY_ISSUED = "penalty_issued"
    PENALTY_SERVED = "penalty_served"
    DRS_STATE_CHANGED = "drs_state_changed"
    FLASHBACK = "flashback"
    LAP_COMPLETED = "lap_completed"
    POSITION_CHANGED = "position_changed"
    PIT_ENTRY = "pit_entry"
    PIT_EXIT = "pit_exit"


class Response(StrEnum):
    """How the agent answers an event by default."""

    CALLOUT = "callout"  # a fixed, pre-recorded radio call (time critical)
    LLM = "llm"  # the engineer model speaks about it
    SILENT = "silent"  # kept as conversation context only


class AfterFinish(StrEnum):
    """What becomes of an event once the player has taken the chequered flag."""

    KEEP = "keep"  # handled as before the finish
    SILENT = "silent"  # recorded, never spoken: the race is over
    DROP = "drop"  # not recorded: after the flag some games teleport the car to the pit box


@dataclass(frozen=True)
class EventTypeSpec:
    """Metadata and subscription defaults for a single canonical event type."""

    event_type: EventType
    response: Response
    description: str
    priority: int
    critical: bool
    mutable: bool
    default_subscribed: dict[SessionType, bool]
    required_capabilities: tuple[str, ...]
    default_ttl_s: float | None
    # Hazards this all-clear answers: it is never throttled after one of them was spoken.
    clears: tuple[EventType, ...] = ()
    # Routine, context-carrying: the model may answer it with silence, and a throttled one is kept as context.
    optional: bool = False
    # A flag announced once per lap while shown.
    once_per_lap_flag: FlagType | None = None
    after_finish: AfterFinish = AfterFinish.KEEP
    # A flashback can make it happen again (the same lap, position or pit stop), so its dedupe is forgotten.
    repeats_after_rewind: bool = False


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


_SPECS: tuple[EventTypeSpec, ...] = (
    EventTypeSpec(
        event_type=EventType.RED_FLAG,
        response=Response.CALLOUT,
        description="Session halted under red flag.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
    ),
    EventTypeSpec(
        event_type=EventType.RACE_FINISHED,
        response=Response.LLM,
        description="Chequered flag shown and session completed.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=60.0,
    ),
    EventTypeSpec(
        event_type=EventType.TELEMETRY_LOST,
        response=Response.CALLOUT,
        description="Sampler heartbeat went stale or telemetry stream stopped.",
        priority=1,
        critical=True,
        mutable=False,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=(),
        default_ttl_s=20.0,
    ),
    EventTypeSpec(
        event_type=EventType.YELLOW_FLAG,
        response=Response.CALLOUT,
        description="Track or sector yellow flag hazard.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=15.0,
    ),
    EventTypeSpec(
        event_type=EventType.GREEN_FLAG,
        response=Response.CALLOUT,
        description="Track returned to green flag conditions.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=10.0,
        clears=(EventType.YELLOW_FLAG, EventType.RED_FLAG, EventType.SAFETY_CAR),
    ),
    EventTypeSpec(
        event_type=EventType.BLUE_FLAG,
        response=Response.CALLOUT,
        description="Blue flag shown to the player: faster car approaching to lap you, let it by.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=10.0,
        once_per_lap_flag=FlagType.BLUE,
    ),
    EventTypeSpec(
        event_type=EventType.LAST_LAP,
        response=Response.CALLOUT,
        description="White flag: the player has started the final lap.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("flags.flag",),
        default_ttl_s=20.0,
        once_per_lap_flag=FlagType.WHITE,
    ),
    EventTypeSpec(
        event_type=EventType.BLACK_FLAG,
        response=Response.CALLOUT,
        description="Black flag: player disqualified or called to the pits.",
        priority=1,
        critical=True,
        mutable=False,  # a disqualification: the driver cannot mute it
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
        once_per_lap_flag=FlagType.BLACK,
    ),
    EventTypeSpec(
        event_type=EventType.ORANGE_FLAG,
        response=Response.CALLOUT,
        description="Black-and-orange (meatball) flag: mechanical problem, pit to repair.",
        priority=1,
        critical=True,
        mutable=True,  # unlike black: repaired in the pit, so the driver may mute it meanwhile
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("flags.flag",),
        default_ttl_s=30.0,
        once_per_lap_flag=FlagType.ORANGE,
    ),
    EventTypeSpec(
        event_type=EventType.SAFETY_CAR,
        response=Response.CALLOUT,
        description="Safety car or virtual safety car deployed, or in this lap (its end is a restart green flag).",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("flags.safety_car",),
        default_ttl_s=30.0,
    ),
    EventTypeSpec(
        event_type=EventType.LOW_FUEL,
        response=Response.CALLOUT,
        description="Remaining fuel crossed a preset low-lap threshold.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("fuel.fuel_in_tank_kg",),
        default_ttl_s=45.0,
    ),
    EventTypeSpec(
        event_type=EventType.TYRE_WEAR_WARNING,
        response=Response.LLM,
        description="Tyre wear crossed a critical threshold or rapid drop detected.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("tyres.fl.wear_pct",),
        default_ttl_s=45.0,
    ),
    EventTypeSpec(
        event_type=EventType.CAR_DAMAGE,
        response=Response.CALLOUT,
        description="New aero, engine or suspension damage, a part off, or the engine overheating on player car.",
        priority=2,
        critical=True,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("own_car.aero_damage_pct",),  # every game reports it
        default_ttl_s=25.0,
    ),
    EventTypeSpec(
        event_type=EventType.WEATHER_CHANGE,
        response=Response.LLM,
        description="Rain starting, building or easing, a new weather name, or a change in the rain forecast.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("weather.rain_pct",),  # every game but AC
        default_ttl_s=60.0,
    ),
    EventTypeSpec(
        event_type=EventType.PENALTY_ISSUED,
        response=Response.LLM,
        description="Time or track-limits penalty issued to player car.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("session.session_type",),
        default_ttl_s=30.0,
    ),
    EventTypeSpec(
        event_type=EventType.PENALTY_SERVED,
        response=Response.LLM,
        description="Player served a drive-through or stop-and-go penalty.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("session.session_type",),
        default_ttl_s=30.0,
    ),
    EventTypeSpec(
        event_type=EventType.DRS_STATE_CHANGED,
        response=Response.LLM,
        description="DRS enabled or disabled by race control.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.drs_allowed",),
        default_ttl_s=15.0,
    ),
    EventTypeSpec(
        event_type=EventType.FLASHBACK,
        response=Response.SILENT,
        description="Simulation timeline rewound via flashback.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=(),
        default_ttl_s=15.0,
    ),
    EventTypeSpec(
        event_type=EventType.LAP_COMPLETED,
        response=Response.LLM,
        description="Player completed a lap with lap time, optional sectors, and position change.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=True),
        required_capabilities=("own_car.current_lap",),
        default_ttl_s=30.0,
        optional=True,
        repeats_after_rewind=True,
    ),
    EventTypeSpec(
        event_type=EventType.POSITION_CHANGED,
        response=Response.LLM,
        description="Player race or qualifying leaderboard position changed.",
        priority=3,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=True, practice=False),
        required_capabilities=("own_car.position",),
        default_ttl_s=20.0,
        optional=True,
        after_finish=AfterFinish.SILENT,
        repeats_after_rewind=True,
    ),
    EventTypeSpec(
        event_type=EventType.PIT_ENTRY,
        response=Response.SILENT,
        description="Player entered the pit lane.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.in_pits",),
        default_ttl_s=25.0,
        after_finish=AfterFinish.DROP,
        repeats_after_rewind=True,
    ),
    EventTypeSpec(
        event_type=EventType.PIT_EXIT,
        response=Response.LLM,
        description="Player exited the pit lane with updated tyres, position, and strategy context.",
        priority=2,
        critical=False,
        mutable=True,
        default_subscribed=_session_defaults(race=True, qualifying=False, practice=False),
        required_capabilities=("own_car.in_pits",),
        default_ttl_s=30.0,
        after_finish=AfterFinish.DROP,
        repeats_after_rewind=True,
    ),
)

EVENT_CATALOG: dict[EventType, EventTypeSpec] = {spec.event_type: spec for spec in _SPECS}


def spec_for(event_type: str) -> EventTypeSpec | None:
    """The spec of an event type by name (as stored in the database); None for an unknown name."""
    try:
        return EVENT_CATALOG.get(EventType(event_type))
    except ValueError:
        return None


def types_with(response: Response) -> frozenset[EventType]:
    return frozenset(t for t, spec in EVENT_CATALOG.items() if spec.response is response)


# All-clear event type -> the hazards it answers.
CLEARED_BY: dict[EventType, frozenset[EventType]] = {
    t: frozenset(spec.clears) for t, spec in EVENT_CATALOG.items() if spec.clears
}

# Routine event types the model may answer with silence.
OPTIONAL_EVENT_TYPES: frozenset[EventType] = frozenset(t for t, spec in EVENT_CATALOG.items() if spec.optional)

# Flag -> the event type announced once per lap while it is shown.
ONCE_PER_LAP_FLAG_EVENTS: dict[FlagType, EventType] = {
    spec.once_per_lap_flag: t for t, spec in EVENT_CATALOG.items() if spec.once_per_lap_flag is not None
}

# Event types the sampler stops recording once the player has finished (AfterFinish.DROP).
DROPPED_AFTER_FINISH: frozenset[EventType] = frozenset(
    t for t, spec in EVENT_CATALOG.items() if spec.after_finish is AfterFinish.DROP
)

# Event types the engineer no longer speaks about once the race is finished.
QUIET_AFTER_FINISH: frozenset[EventType] = frozenset(
    t for t, spec in EVENT_CATALOG.items() if spec.after_finish is not AfterFinish.KEEP
)

# Event types a flashback can make happen again.
REPEATS_AFTER_REWIND: frozenset[EventType] = frozenset(
    t for t, spec in EVENT_CATALOG.items() if spec.repeats_after_rewind
)

# Event types the driver cannot unsubscribe from or mute.
MANDATORY_EVENT_TYPES: frozenset[EventType] = frozenset(t for t, spec in EVENT_CATALOG.items() if not spec.mutable)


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
