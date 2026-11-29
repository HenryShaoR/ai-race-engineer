"""Base TelemetryBuffer abstraction and raw snapshot types."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections import deque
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


class SlotStore:
    """Thread-safe store of the latest payload per slot channel plus a queue of one-shot events.

    Writers (a listener thread, a replay cursor) ``put`` payloads; ``snapshot`` copies the
    slots and drains the events. ``seq`` numbers every put unless the caller supplies its own
    (a recording's).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slots: dict[str, RawSlot] = {}
        self._events: deque[RawEvent] = deque()
        self.seq = 0
        self.last_ts = 0.0

    def put(self, channel: str, data: bytes, timestamp_s: float, *, is_event: bool, seq: int | None = None) -> int:
        with self._lock:
            if seq is None:
                self.seq += 1
                seq = self.seq
            self.last_ts = timestamp_s
            if is_event:
                self._events.append(RawEvent(channel=channel, data=data, timestamp_s=timestamp_s, seq=seq))
            else:
                self._slots[channel] = RawSlot(channel=channel, data=data, timestamp_s=timestamp_s, seq=seq)
            return seq

    def snapshot(self) -> RawSnapshot:
        with self._lock:
            events = tuple(self._events)
            self._events.clear()
            return RawSnapshot(timestamp_s=self.last_ts, slots=dict(self._slots), events=events)

    def drain_events(self) -> list[RawEvent]:
        with self._lock:
            events = list(self._events)
            self._events.clear()
            return events

    def clear(self, last_ts: float | None = None) -> None:
        """Drop slots and events; ``last_ts`` resets the clock (kept when None)."""
        with self._lock:
            self._slots.clear()
            self._events.clear()
            if last_ts is not None:
                self.last_ts = last_ts
