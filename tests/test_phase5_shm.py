"""Phase 5 step 1: ShmBuffer guards for rF2-family blocks, and rF2/LMU recording."""

from __future__ import annotations

from pathlib import Path
import struct
from typing import Callable

import pytest

from racing.devtools.record import SHM_GAME_BLOCKS, probe_shm, record_shm
from racing.sampler.buffers.replay import RecordingReader
from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer


class _Block:
    def __init__(self, shm: "_Shm", name: str) -> None:
        self.shm, self.name = shm, name
        self.size = len(shm.data[name])
        self.closed = False

    def read(self, size: int | None = None) -> bytes:
        self.shm.reads.append(self.name)
        hook = self.shm.on_read.get(self.name)
        if hook is not None:
            hook()
        data = self.shm.data[self.name]
        return data if size is None else data[:size]

    def close(self) -> None:
        self.closed = True


class _Shm:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.on_read: dict[str, Callable[[], None]] = {}
        self.opened: list[str] = []
        self.reads: list[str] = []

    def opener(self, name: str, min_size: int) -> _Block:
        if name not in self.data:
            raise FileNotFoundError(name)
        if len(self.data[name]) < min_size:
            raise ValueError(f"{name}: too small")
        self.opened.append(name)
        return _Block(self, name)


def _versioned(begin: int, end: int | None = None, payload: int = 0, size: int = 32) -> bytes:
    return struct.pack("<IIi", begin, begin if end is None else end, payload) + bytes(size - 12)


def _lock(busy: int) -> bytes:
    return struct.pack("<ii", 0, busy)


def _buffer(shm: _Shm, specs: dict[str, ShmBlockSpec], mono: list[float]) -> ShmBuffer:
    return ShmBuffer(specs, opener=shm.opener, clock=lambda: 100.0 + mono[0],
                     monotonic=lambda: mono[0], stall_s=2.0, reopen_interval_s=1.0, max_read_retries=3)


RF2_SPEC = {"scoring": ShmBlockSpec("$rFactor2SMMP_Scoring$", 32, 0, version_block=True)}
LMU_SPEC = {"data": ShmBlockSpec("LMU_Data", 32, None, guard_name="LMU_SharedMemoryLockData",
                                 reopen_when_unchanged=True)}


def test_version_block_accepts_consistent_copy() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["$rFactor2SMMP_Scoring$"] = _versioned(7, payload=42)
    buf = _buffer(shm, RF2_SPEC, mono)
    slot = buf.snapshot().slots["scoring"]
    assert struct.unpack_from("<i", slot.data, 8)[0] == 42 and buf.torn_reads == 0


def test_version_block_rejects_mid_write_copy() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["$rFactor2SMMP_Scoring$"] = _versioned(8, end=7)  # begin bumped, end not yet
    buf = _buffer(shm, RF2_SPEC, mono)
    assert buf.snapshot().slots == {} and buf.torn_reads == 3


def test_version_block_rejects_copy_overtaken_by_a_write() -> None:
    shm, mono = _Shm(), [0.0]
    name = "$rFactor2SMMP_Scoring$"
    shm.data[name] = _versioned(7, payload=1)
    copies = iter([_versioned(8, payload=2), _versioned(8, payload=2), _versioned(8, payload=2)])
    reads = {"n": 0}

    def writer() -> None:  # the plugin finishes a write between our copy and the re-check
        reads["n"] += 1
        if reads["n"] == 2:
            shm.data[name] = next(copies)

    shm.on_read[name] = writer
    buf = _buffer(shm, RF2_SPEC, mono)
    slot = buf.snapshot().slots["scoring"]
    assert buf.torn_reads == 1
    assert struct.unpack_from("<i", slot.data, 8)[0] == 2  # the retry got the newer frame


def test_version_block_requires_counter_at_zero() -> None:
    with pytest.raises(ValueError, match="counter_offset=0"):
        ShmBlockSpec("$rFactor2SMMP_Scoring$", 32, 4, version_block=True)


def test_guard_busy_skips_copies_until_idle() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["LMU_Data"] = bytes(range(32))
    shm.data["LMU_SharedMemoryLockData"] = _lock(1)
    buf = _buffer(shm, LMU_SPEC, mono)
    assert buf.snapshot().slots == {} and buf.torn_reads == 3
    assert "LMU_Data" not in shm.reads  # never copied while busy
    shm.data["LMU_SharedMemoryLockData"] = _lock(0)
    assert buf.snapshot().slots["data"].data == bytes(range(32))


def test_guard_busy_after_copy_discards_it() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["LMU_Data"] = bytes(32)
    shm.data["LMU_SharedMemoryLockData"] = _lock(0)
    shm.on_read["LMU_Data"] = lambda: shm.data.__setitem__("LMU_SharedMemoryLockData", _lock(1))
    buf = _buffer(shm, LMU_SPEC, mono)
    # The copy is discarded (busy after it); both retries then see the lock still busy.
    assert buf.snapshot().slots == {} and buf.torn_reads == 3
    assert shm.reads.count("LMU_Data") == 1


def test_missing_guard_reads_unguarded_and_retries(caplog: pytest.LogCaptureFixture) -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["LMU_Data"] = bytes(32)
    buf = _buffer(shm, LMU_SPEC, mono)
    with caplog.at_level("WARNING", logger="racing.sampler.shm"):
        assert "data" in buf.snapshot().slots
    assert any("reading unguarded" in r.message for r in caplog.records)
    shm.data["LMU_SharedMemoryLockData"] = _lock(1)
    mono[0] = 1.5  # guard re-open attempt after reopen_interval_s
    shm.data["LMU_Data"] = bytes([1]) * 32
    buf.snapshot()
    assert buf.snapshot().slots["data"].data == bytes(32)  # now guarded: busy copies skipped


def test_unchanged_content_block_reopens_after_stall() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["LMU_Data"] = bytes(32)
    shm.data["LMU_SharedMemoryLockData"] = _lock(0)
    buf = _buffer(shm, LMU_SPEC, mono)
    buf.snapshot()
    mono[0] = 2.5
    buf.snapshot()  # unchanged for >= stall_s: closed for re-open
    assert buf.connected_channels == set()
    mono[0] = 4.0
    buf.snapshot()
    assert shm.opened.count("LMU_Data") == 2 and shm.opened.count("LMU_SharedMemoryLockData") == 2


def test_static_content_block_does_not_reopen() -> None:
    shm, mono = _Shm(), [0.0]
    shm.data["stat"] = bytes(8)
    buf = _buffer(shm, {"static": ShmBlockSpec("stat", 8, None)}, mono)
    buf.snapshot()
    mono[0] = 10.0
    buf.snapshot()
    assert buf.connected_channels == {"static"} and shm.opened == ["stat"]


def test_record_skips_torn_rf2_and_busy_lmu_copies(tmp_path: Path) -> None:
    rf2_copies = iter([_versioned(2, end=1, payload=1), _versioned(3, payload=3)])
    lmu_copies = iter([b"frame-1".ljust(32, b"\0"), b"frame-2".ljust(32, b"\0")])
    locks = iter([_lock(1), _lock(0), _lock(0)])  # busy on the first check, then idle

    def reader(name: str) -> bytes | None:
        if name == "$rFactor2SMMP_Scoring$":
            return next(rf2_copies, None)
        if name == "LMU_SharedMemoryLockData":
            return next(locks, _lock(0))
        if name == "LMU_Data":
            return next(lmu_copies, None)
        return None

    out = tmp_path / "mixed.rec"
    record_shm(block_names={"scoring": "$rFactor2SMMP_Scoring$", "data": "LMU_Data"}, output_path=out,
               game_id="rf2", hz=500.0, duration_s=0.03, reader=reader)
    _header, records = RecordingReader(out).read_all()
    scoring = [r.data for r in records if r.channel == "scoring"]
    lmu = [r.data[:7] for r in records if r.channel == "data"]
    assert [struct.unpack_from("<i", d, 8)[0] for d in scoring] == [3]  # torn copy skipped
    assert lmu == [b"frame-1", b"frame-2"]  # the busy tick read nothing, so no frame was lost


def test_probe_reports_rf2_versions_and_lmu_guard() -> None:
    data = {
        "$rFactor2SMMP_Scoring$": _versioned(11, end=10),
        "LMU_Data": bytes(64),
        "LMU_SharedMemoryLockData": _lock(1),
    }
    rf2 = probe_shm(SHM_GAME_BLOCKS["rf2"], reader=data.get)
    assert (rf2["scoring"]["versionUpdateBegin"], rf2["scoring"]["versionUpdateEnd"]) == (11, 10)
    assert rf2["telemetry"]["found"] is False
    lmu = probe_shm(SHM_GAME_BLOCKS["lmu"], reader=data.get)
    assert lmu["data"]["found"] and lmu["data"]["guard_busy"] is True
