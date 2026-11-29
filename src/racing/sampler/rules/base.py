"""Base EventRule interface and emitted event representation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.common.events.catalog import EVENT_CATALOG, EventType
from racing.sampler.context import FrameContext


@dataclass(frozen=True)
class EmittedEvent:
    """Rule-derived or native event ready to persist in the events table."""

    event_type: EventType
    priority: int
    lap: int | None
    created_at: float
    valid_until: float | None = None
    dedupe_key: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    expire_types: tuple[EventType, ...] = ()

    @classmethod
    def from_catalog(
        cls,
        event_type: EventType,
        *,
        lap: int | None,
        created_at: float,
        dedupe_key: str | None = None,
        payload: dict[str, Any] | None = None,
        expire_types: tuple[EventType, ...] = (),
    ) -> EmittedEvent:
        """An event with the catalog's priority and default time to live."""
        spec = EVENT_CATALOG[event_type]
        ttl = spec.default_ttl_s
        return cls(
            event_type=event_type,
            priority=spec.priority,
            lap=lap,
            created_at=created_at,
            valid_until=created_at + ttl if ttl is not None else None,
            dedupe_key=dedupe_key,
            payload=dict(payload or {}),
            expire_types=expire_types,
        )


class EventRule(ABC):
    """Detector comparing frames to emit canonical events.

    The sink calls ``observe``: on a new session the rule ``reset``s, after a flashback it
    gets ``on_rewind`` (by default a reset too), then it ``evaluate``s the frame.
    """

    def observe(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed:
            self.reset()
        elif ctx.rewound:
            self.on_rewind(ctx.rewind_to_game_time_s)
        return self.evaluate(frame, ctx)

    def reset(self) -> None:
        """Forget per-session state."""

    def on_rewind(self, to_game_time_s: float | None) -> None:
        """The game went back to ``to_game_time_s``: forget what happened after it."""
        self.reset()

    @abstractmethod
    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        """Evaluate the current tick and return any events to emit."""
