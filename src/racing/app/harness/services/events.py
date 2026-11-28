"""EventQueryService: queries historical events regardless of subscriptions or expiry."""

from __future__ import annotations

import time
from typing import Callable, Sequence

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.capabilities import (
    latest_telemetry_timestamp,
    telemetry_health,
)
from racing.common.events.catalog import EVENT_CATALOG


class EventQueryService:
    """Queries recorded race events for retrospective driver questions."""

    def __init__(
        self,
        repo: RaceRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)

    def get_recent_events(
        self,
        *,
        n: int = 10,
        types: Sequence[str] | None = None,
        since_lap: int | None = None,
    ) -> ToolResult:
        """Return up to n recent events filtered optionally by type or minimum lap."""
        if isinstance(n, bool) or not isinstance(n, int) or n <= 0 or n > 100:
            raise ValueError("n must be an integer between 1 and 100")
        if since_lap is not None and (isinstance(since_lap, bool) or not isinstance(since_lap, int) or since_lap < 0):
            raise ValueError("since_lap must be a non-negative integer")
        if types is not None:
            unknown = [t for t in types if t not in EVENT_CATALOG]
            if unknown:
                return ToolResult.unavailable(
                    f"Unknown event type filter: {', '.join(unknown)}"
                )

        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        latest_ts = latest_telemetry_timestamp(self._repo, session)
        health = telemetry_health(
            self._repo,
            now,
            self._stale_threshold_s,
            latest_ts,
        )
        events = self._repo.recent_events(
            n=n,
            types=types,
            since_lap=since_lap,
            session_id=session.id,
        )
        items = [
            {
                "id": ev.id,
                "type": ev.type,
                "priority": ev.priority,
                "critical": ev.critical,
                "lap": ev.lap,
                "created_at": ev.created_at,
                "age_s": round(max(0.0, now - ev.created_at), 3),
                "expired": ev.is_expired(now),
                "payload": ev.payload,
            }
            for ev in events
        ]
        return ToolResult.ok(
            {
                "session_id": session.id,
                "count": len(items),
                "events": items,
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )
