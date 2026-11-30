"""The recording file's header: what any process (the sampler, the GUI) needs to identify a .rec.

A recording starts with ``RECORDING_MAGIC``, a little-endian u32 length and that many bytes of
JSON metadata; the framed records that follow belong to the sampler (``buffers/replay.py``).
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

RECORDING_MAGIC = b"AREREC01"


@dataclass(frozen=True)
class RecordingHeader:
    """File-level metadata stored at the start of a telemetry recording."""

    game_id: str
    transport: str
    created_at: float  # epoch seconds when the capture started; record timestamps count from it


def parse_recording_header(fp: BinaryIO) -> RecordingHeader:
    magic = fp.read(len(RECORDING_MAGIC))
    if magic != RECORDING_MAGIC:
        raise ValueError(f"Invalid recording magic header: {magic!r}")
    raw_len = fp.read(4)
    if len(raw_len) < 4:
        raise EOFError("Truncated metadata length in recording file")
    (meta_len,) = struct.unpack("<I", raw_len)
    meta_bytes = fp.read(meta_len)
    if len(meta_bytes) < meta_len:
        raise EOFError("Truncated metadata payload in recording file")
    meta = json.loads(meta_bytes.decode("utf-8"))
    return RecordingHeader(
        game_id=str(meta["game_id"]),
        transport=str(meta["transport"]),
        created_at=float(meta["created_at"]),
    )


def read_recording_header(path: Path | str) -> RecordingHeader:
    with Path(path).open("rb") as fp:
        return parse_recording_header(fp)
