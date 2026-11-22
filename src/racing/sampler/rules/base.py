"""Base EventRule interface and emitted event representation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.sampler.context import FrameContext


@dataclass(frozen=True)
class EmittedEvent:
    """Rule-derived or native event ready to persist in the events table."""

    event_type: str
    priority: int
    lap: int | None
    created_at: float
    valid_until: float | None = None
    dedupe_key: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    expire_types: tuple[str, ...] = ()


class EventRule(ABC):
    """Stateless or stateful detector comparing frames to emit canonical events."""

    @abstractmethod
    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        """Evaluate the current tick and return any events to emit."""
