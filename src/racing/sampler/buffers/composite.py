"""CompositeBuffer: merge several transports (for example ACC shared memory plus UDP broadcast)."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot, TelemetryBuffer

logger = logging.getLogger("racing.sampler.composite")


class ChannelCollisionError(RuntimeError):
    """Two sub-buffers published the same channel name."""


class CompositeBuffer(TelemetryBuffer):
    """Merges slots and events of several buffers whose channel names are disjoint.

    Sequence numbers stay per sub-buffer: decoders track ``seq`` per channel, so channels
    from different buffers never need a shared counter. A failing optional sub-buffer is
    logged and skipped so the others keep sampling.
    """

    def __init__(self, buffers: Sequence[TelemetryBuffer], *, required: Sequence[bool] | None = None) -> None:
        if not buffers:
            raise ValueError("CompositeBuffer needs at least one buffer")
        self.buffers = list(buffers)
        self._required = list(required) if required is not None else [True] + [False] * (len(buffers) - 1)
        if len(self._required) != len(self.buffers):
            raise ValueError("required must have one entry per buffer")
        self._failed: set[int] = set()
        self._owner: dict[str, int] = {}

    def open(self) -> None:
        for i, buf in enumerate(self.buffers):
            try:
                buf.open()
            except Exception:
                if self._required[i]:
                    raise
                self._failed.add(i)
                logger.exception("Optional buffer %s failed to open; continuing without it", type(buf).__name__)

    def snapshot(self) -> RawSnapshot:
        slots: dict[str, RawSlot] = {}
        events: list[RawEvent] = []
        ts = 0.0
        for i, buf in enumerate(self.buffers):
            if i in self._failed:
                continue
            try:
                snap = buf.snapshot()
            except Exception:
                if self._required[i]:
                    raise
                self._failed.add(i)
                logger.exception("Optional buffer %s failed; continuing without it", type(buf).__name__)
                continue
            for channel, slot in snap.slots.items():
                owner = self._owner.setdefault(channel, i)
                if owner != i or channel in slots:
                    raise ChannelCollisionError(
                        f"channel {channel!r} published by both {type(self.buffers[owner]).__name__} "
                        f"and {type(buf).__name__}"
                    )
                slots[channel] = slot
            events.extend(snap.events)
            ts = max(ts, snap.timestamp_s)
        events.sort(key=lambda e: e.timestamp_s)
        return RawSnapshot(timestamp_s=ts, slots=slots, events=tuple(events))

    def drain_events(self) -> list[RawEvent]:
        drained: list[RawEvent] = []
        for i, buf in enumerate(self.buffers):
            if i not in self._failed:
                drained.extend(buf.drain_events())
        drained.sort(key=lambda e: e.timestamp_s)
        return drained

    def close(self) -> None:
        for buf in self.buffers:
            try:
                buf.close()
            except Exception:
                logger.exception("Error closing %s", type(buf).__name__)
