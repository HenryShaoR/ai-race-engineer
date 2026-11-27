"""Narrow Harness interface and LocalHarness composition root."""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Mapping

from racing.app.harness.event_feed import EventFeed
from racing.app.harness.registry import ToolRegistry
from racing.app.harness.repositories.base import RaceRepository, SubscriptionRepository
from racing.app.harness.repositories.sqlite import (
    SqliteRaceRepository,
    SqliteSubscriptionRepository,
)
from racing.app.harness.services import (
    CapabilityService,
    EventQueryService,
    FuelService,
    GapService,
    RaceSummaryService,
    TyreService,
    latest_telemetry_timestamp,
    telemetry_health,
)
from racing.app.harness.subscriptions import SubscriptionService
from racing.app.harness.tools import build_default_registry
from racing.common.canonical import EventRecord, Provenance, ToolResult
from racing.common.db import apply_migrations, connect_db

logger = logging.getLogger("racing.app.harness")


class Harness(ABC):
    """Narrow boundary between the harness package and the voice agent."""

    @abstractmethod
    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        """Execute a registered tool by name with JSON-compatible arguments."""

    @abstractmethod
    def list_tools(self, provider: str = "canonical") -> list[dict[str, Any]]:
        """Return function-calling tool definitions supported by the active session."""

    @abstractmethod
    def poll_events(self) -> list[EventRecord]:
        """Poll and filter newly arrived events since the last poll."""


class LocalHarness(Harness):
    """In-process Harness backed by repositories, services, ToolRegistry, and EventFeed."""

    def __init__(
        self,
        *,
        race_repo: RaceRepository,
        sub_repo: SubscriptionRepository,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        heartbeat_timeout_s: float | None = 5.0,
        initial_cursor: int | None = None,
        wear_cliff_pct: float = 75.0,
        owned_connections: tuple[sqlite3.Connection, ...] = (),
    ) -> None:
        self._race_repo = race_repo
        self._sub_repo = sub_repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)
        self._owned_connections = list(owned_connections)

        self._capability_service = CapabilityService(
            race_repo,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
        )
        self._subscription_service = SubscriptionService(race_repo, sub_repo)
        self._tyre_service = TyreService(
            race_repo,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
            wear_cliff_pct=wear_cliff_pct,
        )
        self._fuel_service = FuelService(
            race_repo,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
        )
        self._gap_service = GapService(
            race_repo,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
        )
        self._event_query_service = EventQueryService(
            race_repo,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
        )
        self._summary_service = RaceSummaryService(
            race_repo,
            tyre_service=self._tyre_service,
            fuel_service=self._fuel_service,
            gap_service=self._gap_service,
            event_query_service=self._event_query_service,
            subscription_service=self._subscription_service,
            clock=clock,
            stale_threshold_s=stale_threshold_s,
        )
        self._registry: ToolRegistry = build_default_registry(
            capability_service=self._capability_service,
            tyre_service=self._tyre_service,
            fuel_service=self._fuel_service,
            gap_service=self._gap_service,
            event_query_service=self._event_query_service,
            summary_service=self._summary_service,
            subscription_service=self._subscription_service,
        )
        self._event_feed = EventFeed(
            race_repo,
            self._subscription_service,
            clock=clock,
            heartbeat_timeout_s=heartbeat_timeout_s,
            initial_cursor=initial_cursor,
        )

    @classmethod
    def from_db(
        cls,
        conn_or_path: sqlite3.Connection | Path | str,
        *,
        app_conn: sqlite3.Connection | None = None,
        busy_timeout_ms: int = 5000,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        heartbeat_timeout_s: float | None = 5.0,
        initial_cursor: int | None = None,
        wear_cliff_pct: float = 75.0,
    ) -> LocalHarness:
        """Construct a LocalHarness from a SQLite connection or database file path."""
        owned: list[sqlite3.Connection] = []
        if isinstance(conn_or_path, sqlite3.Connection):
            race_conn = conn_or_path
        else:
            race_conn = connect_db(conn_or_path, busy_timeout_ms=busy_timeout_ms)
            apply_migrations(race_conn)
            owned.append(race_conn)

        sub_conn = app_conn if app_conn is not None else race_conn
        return cls(
            race_repo=SqliteRaceRepository(race_conn),
            sub_repo=SqliteSubscriptionRepository(sub_conn),
            clock=clock,
            stale_threshold_s=stale_threshold_s,
            heartbeat_timeout_s=heartbeat_timeout_s,
            initial_cursor=initial_cursor,
            wear_cliff_pct=wear_cliff_pct,
            owned_connections=tuple(owned),
        )

    @property
    def registry(self) -> ToolRegistry:
        """Expose ToolRegistry for inspection or extension."""
        return self._registry

    @property
    def event_feed(self) -> EventFeed:
        """Expose EventFeed for diagnostics."""
        return self._event_feed

    def close(self) -> None:
        """Close any database connections opened by LocalHarness.from_db()."""
        for conn in self._owned_connections:
            conn.close()
        self._owned_connections.clear()

    def __enter__(self) -> LocalHarness:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def list_tools(self, provider: str = "canonical") -> list[dict[str, Any]]:
        session = self._race_repo.active_session()
        if session is None:
            defs = self._registry.as_function_defs(provider, capabilities=None)
        else:
            caps = self._capability_service.effective_capabilities(session.id)
            defs = self._registry.as_function_defs(provider, capabilities=caps)
        logger.debug("Harness.list_tools(provider=%s) -> %d tools", provider, len(defs))
        return defs

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        tool = self._registry.get(name)
        if tool is None:
            result = ToolResult.unavailable(f"Unknown tool: '{name}'")
            logger.debug("Harness.call(%s, args=%s) -> available=%s reason=%s", name, args, result.available, result.reason)
            return result

        session = self._race_repo.active_session()
        if session is not None and tool.required_fields:
            caps = self._capability_service.effective_capabilities(session.id)
            missing = [
                field_path
                for field_path in tool.required_fields
                if caps.get(field_path, Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE
            ]
            if missing:
                health = telemetry_health(
                    self._race_repo,
                    self._clock(),
                    self._stale_threshold_s,
                    latest_telemetry_timestamp(self._race_repo, session),
                )
                result = ToolResult.unavailable(
                    f"Tool '{name}' is unavailable for this game/session "
                    f"(missing fields: {', '.join(missing)})",
                    data_age=health["data_age_s"],
                )
                logger.debug(
                    "Harness.call(%s, args=%s) -> available=%s age=%s reason=%s",
                    name,
                    args,
                    result.available,
                    result.data_age,
                    result.reason,
                )
                return result

        try:
            result = tool.execute(dict(args or {}))
        except (TypeError, ValueError, RuntimeError) as exc:
            result = ToolResult.unavailable(str(exc))
        logger.debug(
            "Harness.call(%s, args=%s) -> available=%s age=%s reason=%s",
            name,
            args,
            result.available,
            result.data_age,
            result.reason,
        )
        return result

    def poll_events(self) -> list[EventRecord]:
        events = self._event_feed.poll()
        if events and logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Harness.poll_events() -> %d event(s): %s",
                len(events),
                [ev.type for ev in events],
            )
        return events
