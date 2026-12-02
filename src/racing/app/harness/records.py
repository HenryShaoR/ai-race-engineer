"""Records the harness hands to the agent: stored events, tool results and radio turns."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from racing.common.serde import Serde


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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
    event_id: int | None = None  # the event this turn spoke about (callouts and proactive turns)
