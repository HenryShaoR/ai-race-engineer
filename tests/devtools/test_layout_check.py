"""Phase 5 step 0: layout_check devtool (header extraction, offset resolution, probe stats)."""

from __future__ import annotations

import ctypes
import json
import struct
from pathlib import Path

import pytest

from racing.devtools.layout_check import PRESETS, BlockStats, Layout, probe

SYNTHETIC_HEADER = r"""
#pragma once
#include <windows.h>
#include <cstdint>
#define MAX_CARS 4
#define LAYOUT_VERSION 14
#pragma pack(push, 4)
enum GamePhase { GP_GARAGE = 0, GP_GREEN = 5, GP_FCY = 6 };
enum class Flag : unsigned char { NONE = 0, YELLOW = 1 };
struct Wheel { double mTemp[3]; float mWear; unsigned char mFlat; };
struct VehicleBase { int mID; char mDriverName[32]; };
struct Vehicle : VehicleBase { double mLapDist; Wheel mWheels[4]; };
struct Block {
  unsigned int mVersionUpdateBegin;
  unsigned int mVersionUpdateEnd;
  DWORD mFlags;
  double mCurrentET;
  signed char mPhase;
  Vehicle mVehicles[MAX_CARS];
  float mGrid[2][3];
  bool mPaused;
  signed char mSector[3];
  Flag mSectorFlags[3];
};
#pragma pack(pop)
"""


class _CWheel(ctypes.Structure):
    _pack_ = 4
    _fields_ = [("mTemp", ctypes.c_double * 3), ("mWear", ctypes.c_float), ("mFlat", ctypes.c_ubyte)]


class _CVehicle(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("mID", ctypes.c_int),
        ("mDriverName", ctypes.c_char * 32),
        ("mLapDist", ctypes.c_double),
        ("mWheels", _CWheel * 4),
    ]


class _CBlock(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("mVersionUpdateBegin", ctypes.c_uint32),
        ("mVersionUpdateEnd", ctypes.c_uint32),
        ("mFlags", ctypes.c_uint32),
        ("mCurrentET", ctypes.c_double),
        ("mPhase", ctypes.c_byte),
        ("mVehicles", _CVehicle * 4),
        ("mGrid", (ctypes.c_float * 3) * 2),
        ("mPaused", ctypes.c_bool),
        ("mSector", ctypes.c_byte * 3),
        ("mSectorFlags", ctypes.c_ubyte * 3),
    ]


@pytest.fixture(scope="module")
def header_layout(tmp_path_factory: pytest.TempPathFactory) -> dict:
    pytest.importorskip("clang.cindex")
    from racing.devtools.layout_check import extract_layout

    header = tmp_path_factory.mktemp("hdr") / "Synthetic.hpp"
    header.write_text(SYNTHETIC_HEADER, encoding="utf-8")
    return extract_layout([header], system_headers=False)  # stubbed windows.h: fast, no SDK needed


def test_headers_match_ctypes_pack4(header_layout: dict) -> None:
    records = header_layout["records"]
    assert records["Block"]["size"] == ctypes.sizeof(_CBlock)
    assert records["Vehicle"]["size"] == ctypes.sizeof(_CVehicle)
    offsets = {f["name"]: f["offset"] for f in records["Block"]["fields"]}
    for name, _ in _CBlock._fields_:
        assert offsets[name] == getattr(_CBlock, name).offset, name
    vehicles = next(f for f in records["Block"]["fields"] if f["name"] == "mVehicles")
    assert vehicles["dims"] == [4] and vehicles["record"] == "Vehicle"
    assert header_layout["enums"]["GamePhase"] == {"GP_GARAGE": 0, "GP_GREEN": 5, "GP_FCY": 6}
    assert header_layout["constants"]["MAX_CARS"] == "4"
    assert "windows.h" in header_layout["stubbed_includes"]
    # Only layout facts are written: no header source text.
    assert "#pragma" not in json.dumps(header_layout)


def test_resolve_and_decode(header_layout: dict) -> None:
    layout = Layout(header_layout)
    block = _CBlock()
    block.mCurrentET = 12.5
    block.mVehicles[2].mID = 7
    block.mVehicles[0].mDriverName = b"Alice"
    block.mGrid[1][2] = 3.0
    block.mSector[0] = 11
    data = bytes(block)

    wear = _CBlock.mVehicles.offset + 2 * ctypes.sizeof(_CVehicle) + _CVehicle.mWheels.offset \
        + 3 * ctypes.sizeof(_CWheel) + _CWheel.mWear.offset
    assert layout.resolve("Block", wear) == "mVehicles[2].mWheels[3].mWear"
    base_id = _CBlock.mVehicles.offset + 2 * ctypes.sizeof(_CVehicle)
    assert layout.resolve("Block", base_id) == "mVehicles[2].mID"  # field from the base class
    grid = _CBlock.mGrid.offset + (1 * 3 + 2) * 4
    assert layout.resolve("Block", grid) == "mGrid[1][2]"

    decoded = layout.decode("Block", data, max_elems=3)
    assert decoded["mCurrentET"] == 12.5
    assert decoded["mVehicles"][0]["mDriverName"] == "Alice"
    assert decoded["mVehicles"][2]["mID"] == 7
    assert decoded["mVehicles"][-1] == "... 4 total"
    assert decoded["mGrid"][1][2] == 3.0
    assert decoded["mSector"][:1] == [11]  # signed char array: numbers, not a string


def test_block_stats_finds_counters_and_clocks() -> None:
    stats = BlockStats(64)
    for i in range(10):
        buf = bytearray(64)
        struct.pack_into("<I", buf, 0, 100 + 2 * i)   # seqlock-style counter (always even)
        struct.pack_into("<I", buf, 8, 0xDEAD0000 if i % 2 else 0x1234)  # noise: goes up and down
        struct.pack_into("<d", buf, 20, 5.0 + i / 60)  # clock at a 4-aligned, not 8-aligned offset
        stats.add(bytes(buf))
    counters = stats.counter_candidates()
    assert counters[0]["offset"] == 0 and counters[0]["odd_fraction"] == 0.0
    assert all(c["offset"] != 8 for c in counters)
    assert any(c["offset"] == 20 for c in stats.clock_candidates())


class _FakeBlock:
    def __init__(self, frames: list[bytes]) -> None:
        self.frames = frames
        self.size = len(frames[0])
        self.i = 0

    def read(self, size: int | None = None) -> bytes:
        data = self.frames[min(self.i // 2, len(self.frames) - 1)]
        self.i += 1  # each tick reads the block twice (copy, then re-read of the header)
        return data[: size or self.size]

    def close(self) -> None:
        pass


def test_probe_reports_begin_end_mismatch(tmp_path: Path) -> None:
    frames = []
    for i in range(20):
        buf = bytearray(256)
        begin = i + 1
        end = begin if i % 5 else begin - 1  # every fifth frame the writer is mid-update
        struct.pack_into("<II", buf, 0, begin, end)
        frames.append(bytes(buf))
    block = _FakeBlock(frames)

    def opener(name: str) -> _FakeBlock:
        if name == "$rFactor2SMMP_Scoring$":
            return block
        raise FileNotFoundError(name)

    report = probe(PRESETS["rf2"], seconds=0.2, hz=100, layout=None, out_dir=tmp_path,
                   snapshots=2, roots={}, opener=opener)
    entry = report["mappings"]["$rFactor2SMMP_Scoring$"]
    assert entry["found"] and entry["mapped_size"] == 256
    assert entry["tear_checks"]["begin_end_mismatch"] >= 1
    assert entry["snapshots"] and (tmp_path / "snapshots" / entry["snapshots"][0]).exists()
    assert report["mappings"]["$rFactor2SMMP_Telemetry$"]["found"] is False


class _InterruptingBlock(_FakeBlock):
    def read(self, size: int | None = None) -> bytes:
        if self.i >= 10:
            raise KeyboardInterrupt
        return super().read(size)


def test_probe_ctrl_c_still_reports(tmp_path: Path) -> None:
    frames = [struct.pack("<II", i + 1, i + 1) + bytes(248) for i in range(20)]

    def opener(name: str) -> _FakeBlock:
        if name == "$rFactor2SMMP_Scoring$":
            return _InterruptingBlock(frames)
        raise FileNotFoundError(name)

    report = probe(PRESETS["rf2"], seconds=30, hz=100, layout=None, out_dir=tmp_path,
                   snapshots=2, roots={}, opener=opener)
    assert report["interrupted"] is True and report["result"] == "ok"
    assert report["mappings"]["$rFactor2SMMP_Scoring$"]["tear_checks"]["reads"] >= 4


def test_expand_paths(header_layout: dict) -> None:
    layout = Layout(header_layout)
    ids = layout.expand("Block", "mVehicles[*].mID")
    assert [p for p, _, _ in ids][:2] == ["mVehicles[0].mID", "mVehicles[1].mID"] and len(ids) == 4
    assert ids[1][1] == _CBlock.mVehicles.offset + ctypes.sizeof(_CVehicle)  # base-class field
    ((path, off, f),) = layout.expand("Block", "mVehicles[2].mWheels[1].mWear")
    assert off == (_CBlock.mVehicles.offset + 2 * ctypes.sizeof(_CVehicle) + _CVehicle.mWheels.offset
                   + ctypes.sizeof(_CWheel) + _CWheel.mWear.offset)
    with pytest.raises(KeyError):
        layout.expand("Block", "mNope")


def test_probe_timeline_logs_changes(header_layout: dict, tmp_path: Path) -> None:
    import dataclasses

    frames = []
    for i in range(30):
        block = _CBlock()
        block.mVersionUpdateBegin = block.mVersionUpdateEnd = i + 1
        block.mCurrentET = 10.0 + i
        block.mPhase = 5 if i < 15 else 6  # green -> full-course yellow
        block.mVehicles[1].mID = 3
        frames.append(bytes(block))
    preset = dataclasses.replace(
        PRESETS["rf2"],
        watch={"$rFactor2SMMP_Scoring$": ("mPhase", "mVehicles[*].mID")},
        watch_clock={"$rFactor2SMMP_Scoring$": "mCurrentET"},
        root_offsets={},  # synthetic frames carry no version-block prefix
    )

    def opener(name: str) -> _FakeBlock:
        if name == "$rFactor2SMMP_Scoring$":
            return _FakeBlock(frames)
        raise FileNotFoundError(name)

    report = probe(preset, seconds=0.5, hz=200, layout=Layout(header_layout), out_dir=tmp_path,
                   snapshots=1, roots={"$rFactor2SMMP_Scoring$": "Block"}, opener=opener)
    changes = [e for e in report["timeline"] if e["path"] == "mPhase"]
    assert len(changes) == 1 and changes[0]["old"] == 5 and changes[0]["new"] == 6
    assert changes[0]["et"] >= 25.0
    assert report["watch_baseline"]["$rFactor2SMMP_Scoring$"]["mVehicles[1].mID"] == 3


def test_probe_applies_root_offset(header_layout: dict, tmp_path: Path) -> None:
    """rF2 plugin mappings put an 8-byte version block in front of the struct."""
    import dataclasses

    frames = []
    for i in range(30):
        block = _CBlock()
        block.mCurrentET = 10.0 + i
        block.mPhase = 5 if i < 15 else 6
        frames.append(struct.pack("<II", i + 1, i + 1) + bytes(block))
    preset = dataclasses.replace(
        PRESETS["rf2"],
        watch={"$rFactor2SMMP_Scoring$": ("mPhase",)},
        watch_clock={"$rFactor2SMMP_Scoring$": "mCurrentET"},
        root_offsets={"$rFactor2SMMP_Scoring$": 8},
    )

    def opener(name: str) -> _FakeBlock:
        if name == "$rFactor2SMMP_Scoring$":
            return _FakeBlock(frames)
        raise FileNotFoundError(name)

    report = probe(preset, seconds=0.5, hz=200, layout=Layout(header_layout), out_dir=tmp_path,
                   snapshots=1, roots={"$rFactor2SMMP_Scoring$": "Block"}, opener=opener)
    entry = report["mappings"]["$rFactor2SMMP_Scoring$"]
    assert entry["root_offset"] == 8 and entry["layout_matches_mapping"]
    assert entry["sampled_size"] == ctypes.sizeof(_CBlock) + 8
    (change,) = [e for e in report["timeline"] if e["path"] == "mPhase"]
    assert (change["old"], change["new"]) == (5, 6) and change["et"] >= 25.0
    assert entry["decoded_last"]["mCurrentET"] >= 25.0
