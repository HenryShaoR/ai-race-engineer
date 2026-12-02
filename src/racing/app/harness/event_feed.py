"""EventFeed: cursor-based event polling with expiry, subscription filtering, and heartbeat checks."""

from __future__ import annotations

import time
from collections.abc import Callable

from racing.app.harness.records import EventRecord
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.subscriptions.service import SubscriptionService
from racing.common.db import SamplerStatus
from racing.common.events.catalog import EVENT_CATALOG, EventType


class EventFeed:
    """Polls newly persisted events, drops expired/unwanted rows, and detects telemetry loss."""

    def __init__(
        self,
        race_repo: RaceRepository,
        subscriptions: SubscriptionService,
        *,
        clock: Callable[[], float] = time.time,
        heartbeat_timeout_s: float | None = 5.0,
        initial_cursor: int | None = None,
    ) -> None:
        self._repo = race_repo
        self._subscriptions = subscriptions
        self._clock = clock
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._cursor = (
            self._repo.latest_event_id()
            if initial_cursor is None
            else int(initial_cursor)
        )

        self._telemetry_was_healthy = False
        self._telemetry_lost_emitted = False
        if self._heartbeat_timeout_s is not None:
            hb = self._repo.heartbeat()
            if (
                hb is not None
                and hb.status is SamplerStatus.RUNNING
                and (self._clock() - hb.updated_at) <= self._heartbeat_timeout_s
            ):
                self._telemetry_was_healthy = True

    @property
    def cursor(self) -> int:
        """Return the highest event ID consumed so far."""
        return self._cursor

    def poll(self) -> list[EventRecord]:
        """Return newly arrived, unexpired, subscribed events since the previous poll."""
        now = self._clock()
        rows = self._repo.events_since(self._cursor)
        survivors: list[EventRecord] = []

        for ev in rows:
            if ev.id is not None and ev.id > self._cursor:
                self._cursor = ev.id
            if ev.type == EventType.TELEMETRY_LOST:
                self._telemetry_lost_emitted = True
            if ev.is_expired(now):
                continue
            if not self._subscriptions.is_wanted(ev):
                continue
            survivors.append(ev)

        if self._heartbeat_timeout_s is not None:
            hb = self._repo.heartbeat()
            if hb is not None:
                hb_age = now - hb.updated_at
                if hb.status is SamplerStatus.RUNNING and hb_age <= self._heartbeat_timeout_s:
                    self._telemetry_was_healthy = True
                    self._telemetry_lost_emitted = False
                elif (
                    self._telemetry_was_healthy
                    and not self._telemetry_lost_emitted
                    and hb_age > self._heartbeat_timeout_s
                ):
                    session = self._repo.active_session()
                    if session is not None and session.ended_at is None:
                        spec = EVENT_CATALOG[EventType.TELEMETRY_LOST]
                        ttl = spec.default_ttl_s or 20.0
                        survivors.append(
                            EventRecord(
                                id=None,
                                session_id=session.id,
                                type=EventType.TELEMETRY_LOST,
                                priority=spec.priority,
                                lap=self._subscriptions.current_lap(session.id),
                                created_at=now,
                                valid_until=now + ttl,
                                dedupe_key=f"heartbeat_stale:{int(hb.updated_at)}",
                                payload={
                                    "heartbeat_age_s": round(max(0.0, hb_age), 3),
                                    "last_status": hb.status,
                                },
                                critical=spec.critical,
                            )
                        )
                        self._telemetry_lost_emitted = True

        return survivors
