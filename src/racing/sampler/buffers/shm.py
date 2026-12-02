"""ShmBuffer: Windows named shared-memory transport with torn-read and stall handling (plan 5.3/5.5)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.shm_consistency import Consistency, ContentCompare, WriteGuard

logger = logging.getLogger("racing.sampler.shm")


class Block(Protocol):
    """Minimal open-block interface (satisfied by win32_mapping.SharedBlock)."""

    size: int

    def read(self, size: int | None = None) -> bytes: ...

    def close(self) -> None: ...


BlockOpener = Callable[[str, int], Block]


@dataclass(frozen=True)
class ShmBlockSpec:
    """One named block: OS mapping name, bytes to copy, and how to copy it consistently."""

    name: str
    size: int
    consistency: Consistency = field(default_factory=ContentCompare)
    guard: WriteGuard | None = None
    # Shown once when the mapping is missing (default: the game is not running yet).
    missing_hint: str | None = None


def _default_opener(name: str, min_size: int) -> Block:
    from racing.sampler.buffers.win32_mapping import SharedBlock

    return SharedBlock(name, min_size=min_size)


class ShmBuffer(TelemetryBuffer):
    """Copies named shared-memory blocks into slots, one slot per channel.

    - A missing mapping means "game not running"; opening is retried every ``reopen_interval_s``.
    - Each block's ``Consistency`` strategy accepts or rejects a copy (a rejected copy is a torn
      read, retried ``max_read_retries`` times) and says whether it holds new data; a copy with
      no new data keeps the previous slot, so ``seq`` only advances on new data.
    - No new data for ``stall_s`` closes and re-opens the block (when the strategy asks for it),
      which picks up a restarted game.
    - A ``WriteGuard`` (LMU): skip a copy while the game's lock mapping reports busy, before or
      after copying. The guard is only read, never taken; if it is missing, reads go unguarded.
    """

    def __init__(
        self,
        blocks: Mapping[str, ShmBlockSpec],
        *,
        opener: BlockOpener | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        stall_s: float = 2.0,
        reopen_interval_s: float = 1.0,
        max_read_retries: int = 3,
    ) -> None:
        self.blocks = dict(blocks)
        self._opener = opener or _default_opener
        self._clock = clock
        self._monotonic = monotonic
        self.stall_s = float(stall_s)
        self.reopen_interval_s = float(reopen_interval_s)
        self.max_read_retries = max(1, int(max_read_retries))

        self._channels = {name: _Channel(spec) for name, spec in self.blocks.items()}
        self._seq = 0
        self.torn_reads = 0

    # ------------------------------------------------------------------ lifecycle

    def open(self) -> None:
        for channel in self._channels.values():
            self._try_open(channel, force=True)

    def close(self) -> None:
        for channel in self._channels.values():
            self._close_block(channel)

    def drain_events(self) -> list[RawEvent]:
        return []

    @property
    def connected_channels(self) -> set[str]:
        return {name for name, ch in self._channels.items() if ch.block is not None}

    # ------------------------------------------------------------------ snapshot

    def snapshot(self) -> RawSnapshot:
        now = self._clock()
        for name, channel in self._channels.items():
            self._poll(name, channel, now)
        slots = {name: ch.slot for name, ch in self._channels.items() if ch.slot is not None}
        return RawSnapshot(timestamp_s=now, slots=slots)

    def _poll(self, name: str, channel: _Channel, now: float) -> None:
        spec = channel.spec
        block = channel.block or self._try_open(channel)
        if block is None:
            return
        data = self._consistent_read(channel, block)
        if data is None:
            return

        mono = self._monotonic()
        key = spec.consistency.change_key(data)
        if channel.has_key and channel.last_key == key:
            stalled = mono - channel.last_change_mono >= self.stall_s
            if spec.consistency.reopen_on_stall and stalled:
                logger.info("Block %s unchanged for %.1fs; re-opening", spec.name, self.stall_s)
                self._close_block(channel)
                channel.last_change_mono = mono
            return
        channel.last_key, channel.has_key = key, True
        channel.last_change_mono = mono
        self._seq += 1
        channel.slot = RawSlot(channel=name, data=data, timestamp_s=now, seq=self._seq)

    def _consistent_read(self, channel: _Channel, block: Block) -> bytes | None:
        spec = channel.spec
        guard = self._guard_for(channel)
        try:
            for _ in range(self.max_read_retries):
                if guard is not None and self._guard_busy(channel, guard):
                    self.torn_reads += 1
                    continue
                data = block.read(spec.size)
                if guard is not None and self._guard_busy(channel, guard):
                    self.torn_reads += 1
                    continue
                if spec.consistency.consistent(data, block.read):
                    return data
                self.torn_reads += 1
        except Exception:
            logger.warning("Read failed for %s; re-opening", spec.name, exc_info=True)
            self._close_block(channel)
            return None
        logger.debug("Block %s kept changing during %d reads; skipping tick", spec.name, self.max_read_retries)
        return None

    # ------------------------------------------------------------------ write guard

    def _guard_for(self, channel: _Channel) -> Block | None:
        """Open the block's write-guard mapping lazily; read unguarded while it is missing."""
        spec = channel.spec
        if spec.guard is None or channel.guard is not None:
            return channel.guard
        mono = self._monotonic()
        if mono < channel.next_guard_attempt:
            return None
        channel.next_guard_attempt = mono + self.reopen_interval_s
        try:
            channel.guard = self._opener(spec.guard.name, spec.guard.size)
        except (FileNotFoundError, ValueError) as exc:
            if not channel.guard_missing_logged:
                channel.guard_missing_logged = True
                logger.warning("Write guard %s for %s unavailable (%s); reading unguarded",
                               spec.guard.name, spec.name, exc)
            return None
        channel.guard_missing_logged = False
        return channel.guard

    def _guard_busy(self, channel: _Channel, guard: Block) -> bool:
        guard_spec = channel.spec.guard
        assert guard_spec is not None
        try:
            return guard_spec.busy(guard.read(guard_spec.size))
        except Exception:
            logger.debug("Write guard %s read failed; re-opening later", guard_spec.name, exc_info=True)
            self._close_guard(channel)
            return False

    def _close_guard(self, channel: _Channel) -> None:
        guard, channel.guard = channel.guard, None
        if guard is not None:
            try:
                guard.close()
            except Exception:
                logger.debug("Error closing guard for %s", channel.spec.name, exc_info=True)

    # ------------------------------------------------------------------ open/close

    def _try_open(self, channel: _Channel, *, force: bool = False) -> Block | None:
        spec = channel.spec
        mono = self._monotonic()
        if not force and mono < channel.next_open_attempt:
            return None
        channel.next_open_attempt = mono + self.reopen_interval_s
        try:
            block = self._opener(spec.name, spec.size)
        except FileNotFoundError:
            if not channel.missing_logged:
                channel.missing_logged = True
                logger.info("Shared memory %s not found (%s)", spec.name, spec.missing_hint or "game not running yet?")
            return None
        except ValueError as exc:  # mapping smaller than the struct: wrong game or layout change
            logger.error("Cannot use %s: %s", spec.name, exc)
            return None
        channel.missing_logged = False
        logger.info("Opened shared memory %s (%d bytes mapped)", spec.name, getattr(block, "size", 0))
        channel.block = block
        channel.last_change_mono = mono
        return block

    def _close_block(self, channel: _Channel) -> None:
        block, channel.block = channel.block, None
        if block is not None:
            try:
                block.close()
            except Exception:
                logger.debug("Error closing block %s", channel.spec.name, exc_info=True)
        if channel.spec.consistency.forget_on_reopen:
            channel.last_key, channel.has_key = None, False
        self._close_guard(channel)  # a restarted game recreates its lock mapping too


@dataclass
class _Channel:
    """One block's open mapping, write guard, last copy and retry bookkeeping."""

    spec: ShmBlockSpec
    block: Block | None = None
    guard: Block | None = None
    slot: RawSlot | None = None
    last_key: Hashable = None
    has_key: bool = False
    last_change_mono: float = 0.0
    next_open_attempt: float = 0.0
    next_guard_attempt: float = 0.0
    missing_logged: bool = False
    guard_missing_logged: bool = False
