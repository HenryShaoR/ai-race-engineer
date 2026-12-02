"""Narrow Harness interface and LocalHarness composition root."""

from __future__ import annotations

import logging
import sqlite3
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from racing.app.harness.event_feed import EventFeed
from racing.app.harness.records import ConversationTurnRecord, EventRecord, ToolResult
from racing.app.harness.registry import ToolRegistry, ToolSchema
from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.app.harness.repositories.base import (
    ConversationRepository,
    RaceRepository,
    SubscriptionRepository,
)
from racing.app.harness.repositories.sqlite import (
    PinnedSqliteRaceRepository,
    SqliteConversationRepository,
    SqliteRaceRepository,
    SqliteSubscriptionRepository,
)
from racing.app.harness.services import (
    latest_telemetry_timestamp,
    telemetry_health,
)
from racing.app.harness.services.bundle import HarnessServices
from racing.app.harness.tools import build_default_registry
from racing.common.canonical import DomainName, Provenance
from racing.common.db import apply_migrations, connect_db

logger = logging.getLogger("racing.app.harness")


class Harness(ABC):
    """Narrow boundary between the harness package and the voice agent."""

    def now(self) -> float:
        """The harness's clock (data ages are measured against it)."""
        return time.time()

    @abstractmethod
    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        """Execute a registered tool by name with JSON-compatible arguments."""

    @abstractmethod
    def list_tools(self, provider: str = ToolSchema.CANONICAL) -> list[dict[str, Any]]:
        """Return function-calling tool definitions supported by the active session."""

    @abstractmethod
    def poll_events(self) -> list[EventRecord]:
        """Poll and filter newly arrived events since the last poll."""

    def record_conversation_turn(self, turn: ConversationTurnRecord) -> int | None:
        """Persist one completed conversation turn if backed by storage."""
        return None

    def recent_conversation(
        self,
        limit: int = 50,
        *,
        session_id: int | None = None,
    ) -> list[ConversationTurnRecord]:
        """Return recent persisted conversation turns in chronological order."""
        return []

    def active_game_id(self) -> str | None:
        """The game id whose rules apply to the active session (its ruleset, e.g. f1_25 for F1 26 under the 2025 rules)."""
        return None

    def active_session_id(self) -> int | None:
        """Return the id of the active session; a new id means a new session (e.g. a restarted race)."""
        return None

    def record_decision(self, event: EventRecord, action: str, reason: str) -> None:
        """Store what the agent decided to do with ``event`` (shown in the GUI's engineer view)."""
        return None

    def publish_status(self, status: dict[str, Any]) -> None:
        """Replace the agent's published status (what it is doing right now)."""
        return None

    def take_commands(self) -> list[dict[str, Any]]:
        """Commands queued for the agent since the last call (typed messages, test callouts)."""
        return []

    def complete_command(self, command_id: int, *, ok: bool, result: Any) -> None:
        """Record a command's outcome."""
        return None


class LocalHarness(Harness):
    """In-process Harness backed by repositories, services, ToolRegistry, and EventFeed."""

    def __init__(
        self,
        *,
        race_repo: RaceRepository,
        sub_repo: SubscriptionRepository,
        conv_repo: ConversationRepository | None = None,
        agent_repo: SqliteAgentStateRepository | None = None,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        heartbeat_timeout_s: float | None = 5.0,
        initial_cursor: int | None = None,
        wear_cliff_pct: float | None = None,
        owned_connections: tuple[sqlite3.Connection, ...] = (),
    ) -> None:
        self._race_repo = race_repo
        self._sub_repo = sub_repo
        self._conv_repo = conv_repo
        self._agent_repo = agent_repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)
        self._owned_connections = list(owned_connections)

        self.services = HarnessServices.build(
            race_repo, sub_repo, clock=clock, stale_threshold_s=stale_threshold_s, wear_cliff_pct=wear_cliff_pct
        )
        self._registry: ToolRegistry = build_default_registry(self.services)
        self._event_feed = EventFeed(
            race_repo,
            self.services.subscriptions,
            clock=clock,
            heartbeat_timeout_s=heartbeat_timeout_s,
            initial_cursor=initial_cursor,
        )

    def now(self) -> float:
        return self._clock()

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
        wear_cliff_pct: float | None = None,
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
            conv_repo=SqliteConversationRepository(sub_conn),
            agent_repo=SqliteAgentStateRepository(sub_conn),
            clock=clock,
            stale_threshold_s=stale_threshold_s,
            heartbeat_timeout_s=heartbeat_timeout_s,
            initial_cursor=initial_cursor,
            wear_cliff_pct=wear_cliff_pct,
            owned_connections=tuple(owned),
        )

    @classmethod
    def for_session(cls, conn: sqlite3.Connection, session_id: int) -> LocalHarness:
        """A harness whose tools answer about ``session_id`` (e.g. a finished race), read-only use."""
        return cls(
            race_repo=PinnedSqliteRaceRepository(conn, session_id),
            sub_repo=SqliteSubscriptionRepository(conn),
            heartbeat_timeout_s=None,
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

    def list_tools(self, provider: str = ToolSchema.CANONICAL) -> list[dict[str, Any]]:
        session = self._race_repo.active_session()
        if session is None:
            defs = self._registry.as_function_defs(provider, capabilities=None)
        else:
            caps = self.services.capabilities.effective_capabilities(session.id)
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
            caps = self.services.capabilities.effective_capabilities(session.id)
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

    def record_conversation_turn(self, turn: ConversationTurnRecord) -> int | None:
        if self._conv_repo is None:
            return None
        resolved_sid = turn.session_id
        if resolved_sid is None:
            sess = self._race_repo.active_session()
            resolved_sid = sess.id if sess is not None else None
        resolved_lap = turn.lap
        if resolved_lap is None and resolved_sid is not None:
            own_snap = self._race_repo.current(DomainName.OWN_CAR, resolved_sid)
            if own_snap is not None and getattr(own_snap.state, "current_lap", None) is not None:
                resolved_lap = own_snap.state.current_lap
        record = ConversationTurnRecord(
            id=turn.id,
            session_id=resolved_sid,
            created_at=turn.created_at,
            lap=resolved_lap,
            turn_kind=turn.turn_kind,
            provider=turn.provider,
            model=turn.model,
            text_in=turn.text_in,
            text_out=turn.text_out,
            tool_calls=list(turn.tool_calls),
            cancelled=turn.cancelled,
            latency_ms=dict(turn.latency_ms),
            event_id=turn.event_id,
        )
        row_id = self._conv_repo.append(record)
        logger.debug(
            "Harness.record_conversation_turn(id=%d, session_id=%s, lap=%s, kind=%s)",
            row_id,
            resolved_sid,
            resolved_lap,
            record.turn_kind,
        )
        return row_id

    def recent_conversation(
        self,
        limit: int = 50,
        *,
        session_id: int | None = None,
    ) -> list[ConversationTurnRecord]:
        if self._conv_repo is None:
            return []
        resolved_sid = session_id
        if resolved_sid is None:
            sess = self._race_repo.active_session()
            resolved_sid = sess.id if sess is not None else None
        return self._conv_repo.list_recent(limit=limit, session_id=resolved_sid)

    def active_session_id(self) -> int | None:
        sess = self._race_repo.active_session()
        return sess.id if sess is not None else None

    def record_decision(self, event: EventRecord, action: str, reason: str) -> None:
        if self._agent_repo is None:
            return
        self._agent_repo.add_decision(
            session_id=event.session_id or None, event_id=event.id, event_type=event.type, lap=event.lap,
            created_at=self._clock(), action=action, reason=reason,
        )

    def publish_status(self, status: dict[str, Any]) -> None:
        if self._agent_repo is not None:
            # Wall time, not the (possibly replayed) race clock: the GUI judges freshness by it.
            self._agent_repo.set_status(status, time.time())

    def take_commands(self) -> list[dict[str, Any]]:
        # Commands are timed by the wall clock the GUI used, not the (possibly replayed) race clock.
        return self._agent_repo.take_pending_commands(time.time()) if self._agent_repo is not None else []

    def complete_command(self, command_id: int, *, ok: bool, result: Any) -> None:
        if self._agent_repo is not None:
            self._agent_repo.complete_command(command_id, ok=ok, result=result, completed_at=time.time())

    def active_game_id(self) -> str | None:
        sess = self._race_repo.active_session()
        if sess is None:
            return None
        snap = self._race_repo.current(DomainName.SESSION, sess.id)
        ruleset = snap.state.ruleset if snap is not None and snap.state is not None else None
        return ruleset or sess.game_id
