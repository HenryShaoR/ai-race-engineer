"""Base TelemetryBuffer abstraction and raw snapshot types."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import TracebackType


@dataclass(frozen=True)
class RawSlot:
    """Latest raw payload received on a slot-based channel (stateful packet or memory block)."""

    channel: str
    data: bytes
    timestamp_s: float
    seq: int


@dataclass(frozen=True)
class RawEvent:
    """Discrete one-shot raw payload queued so successive events are never overwritten."""

    channel: str
    data: bytes
    timestamp_s: float
    seq: int


@dataclass(frozen=True)
class RawSnapshot:
    """Consistent view of latest slots and queued one-shot events returned by a buffer."""

    timestamp_s: float
    slots: dict[str, RawSlot]
    events: tuple[RawEvent, ...] = ()


class TelemetryBuffer(ABC):
    """Transport-agnostic source of raw telemetry snapshots and discrete native events."""

    def __enter__(self) -> TelemetryBuffer:
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @abstractmethod
    def open(self) -> None:
        """Acquire the underlying transport or fixture handle."""

    @abstractmethod
    def snapshot(self) -> RawSnapshot:
        """Return latest slot states plus any queued discrete events."""

    @abstractmethod
    def drain_events(self) -> list[RawEvent]:
        """Drain and return queued discrete events."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying resources."""
