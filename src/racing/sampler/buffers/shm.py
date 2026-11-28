"""ShmBuffer: Windows named shared-memory transport with torn-read and stall handling (plan 5.3/5.5)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Hashable, Mapping, Protocol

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

        self._open: dict[str, Block] = {}
        self._guards: dict[str, Block] = {}
        self._next_guard_attempt: dict[str, float] = {}
        self._guard_missing_logged: set[str] = set()
        self._next_open_attempt: dict[str, float] = {}
        self._slots: dict[str, RawSlot] = {}
        self._last_key: dict[str, Hashable] = {}
        self._last_change_mono: dict[str, float] = {}
        self._missing_logged: set[str] = set()
        self._seq = 0
        self.torn_reads = 0

    # ------------------------------------------------------------------ lifecycle

    def open(self) -> None:
        for channel in self.blocks:
            self._try_open(channel, force=True)

    def close(self) -> None:
        for channel in list(self._open):
            self._close_block(channel)

    def drain_events(self) -> list[RawEvent]:
        return []

    @property
    def connected_channels(self) -> set[str]:
        return set(self._open)

    # ------------------------------------------------------------------ snapshot

    def snapshot(self) -> RawSnapshot:
        now = self._clock()
        for channel in self.blocks:
            self._poll_channel(channel, now)
        return RawSnapshot(timestamp_s=now, slots=dict(self._slots))

    def _poll_channel(self, channel: str, now: float) -> None:
        spec = self.blocks[channel]
        block = self._open.get(channel) or self._try_open(channel)
        if block is None:
            return

        data = self._consistent_read(channel, block, spec)
        if data is None:
            return

        mono = self._monotonic()
        key = spec.consistency.change_key(data)
        if channel in self._last_key and self._last_key[channel] == key:
            stalled = mono - self._last_change_mono.get(channel, mono) >= self.stall_s
            if spec.consistency.reopen_on_stall and stalled:
                logger.info("Block %s unchanged for %.1fs; re-opening", spec.name, self.stall_s)
                self._close_block(channel)
                self._last_change_mono[channel] = mono
            return
        self._last_key[channel] = key
        self._last_change_mono[channel] = mono
        self._seq += 1
        self._slots[channel] = RawSlot(channel=channel, data=data, timestamp_s=now, seq=self._seq)

    def _consistent_read(self, channel: str, block: Block, spec: ShmBlockSpec) -> bytes | None:
        guard = self._guard_for(channel, spec)
        try:
            for _ in range(self.max_read_retries):
                if guard is not None and self._guard_busy(channel, guard, spec):
                    self.torn_reads += 1
                    continue
                data = block.read(spec.size)
                if guard is not None and self._guard_busy(channel, guard, spec):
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

    def _guard_for(self, channel: str, spec: ShmBlockSpec) -> Block | None:
        """Open the block's write-guard mapping lazily; read unguarded while it is missing."""
        if spec.guard is None:
            return None
        guard = self._guards.get(channel)
        if guard is not None:
            return guard
        mono = self._monotonic()
        if mono < self._next_guard_attempt.get(channel, 0.0):
            return None
        self._next_guard_attempt[channel] = mono + self.reopen_interval_s
        try:
            guard = self._opener(spec.guard.name, spec.guard.size)
        except (FileNotFoundError, ValueError) as exc:
            if channel not in self._guard_missing_logged:
                self._guard_missing_logged.add(channel)
                logger.warning("Write guard %s for %s unavailable (%s); reading unguarded",
                               spec.guard.name, spec.name, exc)
            return None
        self._guard_missing_logged.discard(channel)
        self._guards[channel] = guard
        return guard

    def _guard_busy(self, channel: str, guard: Block, spec: ShmBlockSpec) -> bool:
        try:
            return spec.guard.busy(guard.read(spec.guard.size))
        except Exception:
            logger.debug("Write guard %s read failed; re-opening later", spec.guard.name, exc_info=True)
            self._close_guard(channel)
            return False

    def _close_guard(self, channel: str) -> None:
        guard = self._guards.pop(channel, None)
        if guard is not None:
            try:
                guard.close()
            except Exception:
                logger.debug("Error closing guard for %s", channel, exc_info=True)

    # ------------------------------------------------------------------ open/close

    def _try_open(self, channel: str, *, force: bool = False) -> Block | None:
        spec = self.blocks[channel]
        mono = self._monotonic()
        if not force and mono < self._next_open_attempt.get(channel, 0.0):
            return None
        self._next_open_attempt[channel] = mono + self.reopen_interval_s
        try:
            block = self._opener(spec.name, spec.size)
        except FileNotFoundError:
            if channel not in self._missing_logged:
                self._missing_logged.add(channel)
                logger.info("Shared memory %s not found (%s)", spec.name, spec.missing_hint or "game not running yet?")
            return None
        except ValueError as exc:  # mapping smaller than the struct: wrong game or layout change
            logger.error("Cannot use %s: %s", spec.name, exc)
            return None
        if channel in self._missing_logged:
            self._missing_logged.discard(channel)
        logger.info("Opened shared memory %s (%d bytes mapped)", spec.name, getattr(block, "size", 0))
        self._open[channel] = block
        self._last_change_mono[channel] = mono
        return block

    def _close_block(self, channel: str) -> None:
        block = self._open.pop(channel, None)
        if block is not None:
            try:
                block.close()
            except Exception:
                logger.debug("Error closing block %s", channel, exc_info=True)
        if self.blocks[channel].consistency.forget_on_reopen:
            self._last_key.pop(channel, None)
        self._close_guard(channel)  # a restarted game recreates its lock mapping too
