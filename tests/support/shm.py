"""Test helpers moved from test_phase5_shm.py."""

from __future__ import annotations

import struct

from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer
from tests.support.fakes import FakeShm


def versioned_block(begin: int, end: int | None = None, payload: int = 0, size: int = 32) -> bytes:
    return struct.pack("<IIi", begin, begin if end is None else end, payload) + bytes(size - 12)


def lock_block(busy: int) -> bytes:
    return struct.pack("<ii", 0, busy)


def shm_buffer(shm: FakeShm, specs: dict[str, ShmBlockSpec], mono: list[float]) -> ShmBuffer:
    return ShmBuffer(specs, opener=shm.opener, clock=lambda: 100.0 + mono[0],
                     monotonic=lambda: mono[0], stall_s=2.0, reopen_interval_s=1.0, max_read_retries=3)
