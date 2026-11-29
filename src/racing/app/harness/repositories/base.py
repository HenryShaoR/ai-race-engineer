"""Abstract repository interfaces and persisted domain record dataclasses."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from racing.app.harness.records import ConversationTurnRecord, EventRecord
from racing.common.canonical import (
    DomainName,
    FlagsState,
    FuelState,
    OwnCarState,
    Provenance,
    SessionType,
    TyresState,
    WeatherState,
)


@dataclass(frozen=True)
class SessionRecord:
    """Persisted session metadata and declared per-field capabilities."""

    id: int
    session_uid: str | None
    game_id: str
    track: str | None
    session_type: SessionType
    started_at: float
    ended_at: float | None
    capabilities: dict[str, Provenance] = field(default_factory=dict)


@dataclass(frozen=True)
class HeartbeatRecord:
    """Latest sampler liveness heartbeat."""

    updated_at: float
    game_id: str | None
    status: str


@dataclass(frozen=True)
class DomainSnapshot:
    """Latest persisted canonical domain state with freshness timestamp and sequence."""

    session_id: int
    domain: DomainName
    state: Any
    updated_at: float
    seq: int


@dataclass(frozen=True)
class LapRecord:
    """Completed lap record persisted by LapSink."""

    session_id: int
    lap_number: int
    driver_car_index: int
    lap_time_ms: int | None
    sector1_ms: int | None
    sector2_ms: int | None
    sector3_ms: int | None
    compound: str | None
    fuel_start_kg: float | None
    fuel_end_kg: float | None
    is_valid: bool
    recorded_at: float
    completed_game_time_s: float | None
    position_start: int | None = None
    position_end: int | None = None


@dataclass(frozen=True)
class PitStopRecord:
    """One car's pit-lane visit, persisted by PitStopSink."""

    car_index: int
    is_player: bool
    lap: int | None
    entered_at: float
    exited_at: float
    entry_distance_m: float | None
    exit_distance_m: float | None
    stationary_s: float | None  # the player's only; unknown for other cars


@dataclass(frozen=True)
class LapProfile:
    """Time into a lap against distance into it (from the 10 Hz trace), and the lap's time."""

    lap_number: int
    lap_time_s: float
    distance_m: tuple[float, ...]
    time_s: tuple[float, ...]


@dataclass(frozen=True)
class SampleRecord:
    """Downsampled historical telemetry snapshot persisted by SampleSink."""

    id: int
    session_id: int
    lap_number: int | None
    sector: int | None
    recorded_at: float
    game_time_s: float | None
    own_car: OwnCarState | None = None
    fuel: FuelState | None = None
    tyres: TyresState | None = None
    weather: WeatherState | None = None
    flags: FlagsState | None = None


@dataclass(frozen=True)
class SubscriptionRecord:
    """Persisted event subscription preference for a session."""

    session_id: int
    event_type: str
    subscribed: bool
    params: dict[str, Any] = field(default_factory=dict)
    muted_until_lap: int | None = None


class RaceRepository(ABC):
    """Read-only repository interface for sampler-owned telemetry tables."""

    @abstractmethod
    def active_session(self) -> SessionRecord | None:
        """Return the most recent session, or None if no session exists yet."""

    @abstractmethod
    def get_session(self, session_id: int) -> SessionRecord | None:
        """Return a specific session by primary key, or None if missing."""

    @abstractmethod
    def heartbeat(self) -> HeartbeatRecord | None:
        """Return the sampler heartbeat row, or None if never written."""

    @abstractmethod
    def current(
        self,
        domain: DomainName | str,
        session_id: int | None = None,
    ) -> DomainSnapshot | None:
        """Return the latest DomainSnapshot for a domain in the active or given session."""

    @abstractmethod
    def current_all(self, session_id: int | None = None) -> dict[DomainName, DomainSnapshot]:
        """Return all persisted DomainSnapshots for the active or given session."""

    @abstractmethod
    def laps(
        self,
        n: int | None = 10,
        *,
        session_id: int | None = None,
        driver_car_index: int | None = None,
    ) -> list[LapRecord]:
        """Return completed laps ordered chronologically (up to latest n, or all if n is None)."""

    @abstractmethod
    def samples(
        self,
        limit: int = 200,
        *,
        session_id: int | None = None,
    ) -> list[SampleRecord]:
        """Return up to the latest limit samples ordered chronologically by id."""

    @abstractmethod
    def lap_boundary_samples(
        self,
        session_id: int | None = None,
    ) -> list[SampleRecord]:
        """Return the earliest and latest sample per lap (plus the final sample), ordered by id."""

    @abstractmethod
    def latest_event_id(self) -> int:
        """Return the current maximum event ID in the events table, or 0 if empty."""

    @abstractmethod
    def events_since(
        self,
        cursor: int,
        *,
        session_id: int | None = None,
        limit: int = 500,
    ) -> list[EventRecord]:
        """Return events with id > cursor ordered ascending by id."""

    @abstractmethod
    def recent_events(
        self,
        n: int = 20,
        *,
        types: Sequence[str] | None = None,
        since_lap: int | None = None,
        session_id: int | None = None,
    ) -> list[EventRecord]:
        """Return up to n most recent events regardless of subscriptions or expiry."""

    @abstractmethod
    def capabilities(self, session_id: int | None = None) -> dict[str, Provenance]:
        """Return declared field capabilities for the active or specified session."""

    @abstractmethod
    def pit_stops(self, session_id: int) -> list[PitStopRecord]:
        """Every car's pit-lane visits in the session, oldest first."""

    @abstractmethod
    def reference_lap_profile(self, session_id: int) -> LapProfile | None:
        """The player's fastest valid lap without a pit visit, as time against distance (None without a trace)."""


class SubscriptionRepository(ABC):
    """Persistence interface for app-owned per-session event subscriptions."""

    @abstractmethod
    def list_for_session(self, session_id: int) -> dict[str, SubscriptionRecord]:
        """Return all subscription rows for a session keyed by event_type."""

    @abstractmethod
    def upsert(
        self,
        session_id: int,
        event_type: str,
        *,
        subscribed: bool,
        muted_until_lap: int | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        """Insert or update a single event subscription preference."""

    @abstractmethod
    def upsert_many(
        self,
        session_id: int,
        rows: Iterable[SubscriptionRecord],
        *,
        overwrite: bool = False,
    ) -> None:
        """Insert or update multiple event subscription rows atomically."""


class ConversationRepository(ABC):
    """Persistence interface for app-owned radio conversation history."""

    @abstractmethod
    def append(self, record: ConversationTurnRecord) -> int:
        """Insert one conversation turn row and return its database ID."""

    @abstractmethod
    def list_recent(
        self,
        limit: int = 50,
        *,
        session_id: int | None = None,
    ) -> list[ConversationTurnRecord]:
        """Return up to the most recent limit turns ordered chronologically."""
