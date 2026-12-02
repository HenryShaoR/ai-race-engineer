"""EventRecord builders for agent and harness tests."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import EventRecord


def event_record(
    event_type: str,
    *,
    event_id: int | None = None,
    session_id: int = 1,
    priority: int = 2,
    lap: int | None = 5,
    created_at: float = 100.0,
    valid_until: float | None = None,
    dedupe_key: str | None = None,
    payload: Mapping[str, Any] | None = None,
    critical: bool = False,
) -> EventRecord:
    """An event as the feed delivers it; every field has a test default."""
    return EventRecord(
        id=event_id,
        session_id=session_id,
        type=event_type,
        priority=priority,
        lap=lap,
        created_at=created_at,
        valid_until=valid_until,
        dedupe_key=dedupe_key,
        payload=dict(payload or {}),
        critical=critical,
    )


# An event the agent tests treat as live: valid until 130 s (their clocks start at 100 s).
fresh_event = functools.partial(event_record, valid_until=130.0)
