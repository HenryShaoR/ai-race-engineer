"""How to take a consistent copy of a shared-memory block, per game.

Games write their blocks without a lock we can take, so a copy can be torn (half old, half
new). Each block declares one ``Consistency`` strategy, matching what its game provides:

- ``Counter``: an int32 update counter (AC/ACC ``packetId``): unchanged before and after the
  copy, and new data exactly when it moves.
- ``Seqlock``: a counter that is odd while the writer is mid-update (AMS2, our AC app).
- ``VersionBlock``: rF2 plugin blocks start with uint32 ``mVersionUpdateBegin`` / ``End``,
  equal in a consistent copy and unchanged right after it.
- ``ContentCompare``: no counter (AC/ACC static, LMU): any copy is taken, and new data is a
  change in content.

A ``WriteGuard`` is a separate lock mapping whose int32 is non-zero while the game writes
(LMU's ``LMU_SharedMemoryLockData`` {waiters, busy}). It is only read, never taken.
"""

from __future__ import annotations

import struct
from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable
from dataclasses import dataclass

Reread = Callable[[int], bytes]  # read the first n bytes of the block again


class Consistency(ABC):
    """Strategy for one block: is a copy consistent, and what identifies new data."""

    #: Re-open the block after ``stall_s`` without new data (picks up a restarted game).
    reopen_on_stall: bool = True
    #: After a re-open the first copy counts as new data (a restarted game restarts its counter).
    forget_on_reopen: bool = True

    @abstractmethod
    def consistent(self, data: bytes, reread: Reread) -> bool:
        """True when ``data`` is a whole copy (``reread`` reads the block again)."""

    @abstractmethod
    def change_key(self, data: bytes) -> Hashable:
        """A value that changes exactly when the block holds new data."""


@dataclass(frozen=True)
class Counter(Consistency):
    offset: int = 0

    def _read(self, data: bytes) -> int:
        return struct.unpack_from("<i", data, self.offset)[0]

    def consistent(self, data: bytes, reread: Reread) -> bool:
        return self._read(data) == self._read(reread(self.offset + 4))

    def change_key(self, data: bytes) -> Hashable:
        return self._read(data)


@dataclass(frozen=True)
class Seqlock(Counter):
    def consistent(self, data: bytes, reread: Reread) -> bool:
        return self._read(data) % 2 == 0 and super().consistent(data, reread)


@dataclass(frozen=True)
class VersionBlock(Consistency):
    def consistent(self, data: bytes, reread: Reread) -> bool:
        begin, end = struct.unpack_from("<II", data, 0)
        return begin == end and reread(8)[:8] == data[:8]

    def change_key(self, data: bytes) -> Hashable:
        return struct.unpack_from("<i", data, 0)[0]


@dataclass(frozen=True)
class ContentCompare(Consistency):
    #: Off for truly static blocks, which legitimately never change.
    reopen_on_stall: bool = False
    forget_on_reopen: bool = False

    def consistent(self, data: bytes, reread: Reread) -> bool:
        return True

    def change_key(self, data: bytes) -> Hashable:
        return data


@dataclass(frozen=True)
class WriteGuard:
    """A lock mapping whose int32 at ``busy_offset`` is non-zero while the game writes."""

    name: str
    busy_offset: int = 4

    @property
    def size(self) -> int:
        return self.busy_offset + 4

    def busy(self, raw: bytes) -> bool:
        return len(raw) >= self.size and struct.unpack_from("<i", raw, self.busy_offset)[0] != 0
