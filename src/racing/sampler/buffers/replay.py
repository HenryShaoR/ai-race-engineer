"""Binary recording format and ReplayBuffer for fixture-driven development and tests."""

from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Callable, Iterator

from racing.sampler.buffers.base import RawEvent, RawSnapshot, SlotStore, TelemetryBuffer

RECORDING_MAGIC = b"AREREC01"
_RECORD_HEADER_STRUCT = struct.Struct("<BdQII")


class RecordType(IntEnum):
    """Discriminant for framed records inside a recording file."""

    SLOT = 0
    EVENT = 1


@dataclass(frozen=True)
class RecordingHeader:
    """File-level metadata stored at the start of a telemetry recording."""

    game_id: str
    transport: str
    created_at: float


@dataclass(frozen=True)
class RecordedRecord:
    """Single slot update or discrete event read from a recording file."""

    record_type: RecordType
    timestamp_s: float
    seq: int
    channel: str
    data: bytes


class RecordingWriter:
    """Writes a RecordingHeader followed by length-framed slot and event records."""

    def __init__(
        self,
        path: Path | str,
        *,
        game_id: str,
        transport: str,
        created_at: float | None = None,
    ) -> None:
        self.path = Path(path)
        self.header = RecordingHeader(
            game_id=game_id,
            transport=transport,
            created_at=time.time() if created_at is None else float(created_at),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.path.open("wb")
        self._write_header()

    def __enter__(self) -> RecordingWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _write_header(self) -> None:
        meta_bytes = json.dumps(
            {
                "game_id": self.header.game_id,
                "transport": self.header.transport,
                "created_at": self.header.created_at,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        self._fp.write(RECORDING_MAGIC)
        self._fp.write(struct.pack("<I", len(meta_bytes)))
        self._fp.write(meta_bytes)

    def write_record(
        self,
        record_type: RecordType,
        channel: str,
        data: bytes,
        timestamp_s: float,
        seq: int,
    ) -> None:
        """Append a single slot or event frame to the recording."""
        channel_bytes = channel.encode("utf-8")
        frame_header = _RECORD_HEADER_STRUCT.pack(
            int(record_type),
            float(timestamp_s),
            int(seq),
            len(channel_bytes),
            len(data),
        )
        self._fp.write(frame_header)
        self._fp.write(channel_bytes)
        self._fp.write(data)

    def write_slot(self, channel: str, data: bytes, timestamp_s: float, seq: int) -> None:
        """Append a stateful slot update."""
        self.write_record(RecordType.SLOT, channel, data, timestamp_s, seq)

    def write_event(self, channel: str, data: bytes, timestamp_s: float, seq: int) -> None:
        """Append a discrete one-shot event."""
        self.write_record(RecordType.EVENT, channel, data, timestamp_s, seq)

    def flush(self) -> None:
        if not self._fp.closed:
            self._fp.flush()

    def close(self) -> None:
        if not self._fp.closed:
            self._fp.flush()
            self._fp.close()


# Channels a recording may carry under an older name: F1's motion packet was recorded as
# "f1.packet_0" before it was decoded.
RENAMED_CHANNELS = {"f1.packet_0": "f1.motion"}


def _current_name(channel: str) -> str:
    return RENAMED_CHANNELS.get(channel, channel)


class RecordingReader:
    """Reads header metadata and framed records from a telemetry recording."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def read_header(self) -> RecordingHeader:
        with self.path.open("rb") as fp:
            return self._parse_header(fp)

    def __iter__(self) -> Iterator[RecordedRecord]:
        with self.path.open("rb") as fp:
            self._parse_header(fp)
            while True:
                raw_hdr = fp.read(_RECORD_HEADER_STRUCT.size)
                if not raw_hdr:
                    break
                if len(raw_hdr) < _RECORD_HEADER_STRUCT.size:
                    raise EOFError("Truncated record header in recording file")
                rec_type, timestamp_s, seq, chan_len, payload_len = (
                    _RECORD_HEADER_STRUCT.unpack(raw_hdr)
                )
                channel_bytes = fp.read(chan_len)
                payload_bytes = fp.read(payload_len)
                if len(channel_bytes) < chan_len or len(payload_bytes) < payload_len:
                    raise EOFError("Truncated record payload in recording file")
                yield RecordedRecord(
                    record_type=RecordType(rec_type),
                    timestamp_s=timestamp_s,
                    seq=seq,
                    channel=_current_name(channel_bytes.decode("utf-8")),
                    data=payload_bytes,
                )

    def read_all(self) -> tuple[RecordingHeader, list[RecordedRecord]]:
        header = self.read_header()
        records = list(self)
        return header, records

    @staticmethod
    def _parse_header(fp) -> RecordingHeader:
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


class ReplayBuffer(TelemetryBuffer):
    """Streams a recorded session back at real-time speed, accelerated speed, or manually.

    Recordings store timestamps relative to the start of the capture. With ``wall_clock`` every
    timestamp is shifted so the first record lands at the wall-clock time the replay is opened;
    durations within the recording are kept, so timestamps run ahead of wall time at speed > 1.
    That lets a live agent (which uses ``time.time()``) read a replay without expiring its events.
    With ``recorded_time`` they are shifted to when the recording was made instead (its header's
    ``created_at`` is the capture's start), so an imported session shows the day it was driven.
    """

    def __init__(
        self,
        recording_path: Path | str,
        *,
        speed: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: bool = False,
        wall_time: Callable[[], float] = time.time,
        recorded_time: bool = False,
    ) -> None:
        if wall_clock and recorded_time:
            raise ValueError("Use either wall_clock or recorded_time, not both")
        if speed < 0.0:
            raise ValueError("Replay speed must be non-negative")
        self.recording_path = Path(recording_path)
        self.speed = float(speed)
        self.wall_clock = bool(wall_clock)
        self.recorded_time = bool(recorded_time)
        self._wall_time = wall_time
        self._offset_s = 0.0
        self._clock = clock
        self.header: RecordingHeader | None = None
        self._records: list[RecordedRecord] = []
        self._cursor = 0
        self._store = SlotStore()
        self._start_real_s: float | None = None
        self._is_open = False

    @property
    def finished(self) -> bool:
        """Return True once every record in the recording has been applied."""
        return self._cursor >= len(self._records)

    @property
    def last_timestamp_s(self) -> float:
        """Return the timestamp of the most recently applied record."""
        return self._store.last_ts

    def open(self) -> None:
        reader = RecordingReader(self.recording_path)
        self.header, self._records = reader.read_all()
        self._cursor = 0
        first_ts = self._records[0].timestamp_s if self._records else 0.0
        if self.wall_clock:
            self._offset_s = self._wall_time() - first_ts
        else:
            self._offset_s = self.header.created_at if self.recorded_time else 0.0
        self._store.clear(first_ts + self._offset_s)
        self._start_real_s = None
        self._is_open = True

    def step(self, max_records: int = 1) -> int:
        """Apply up to max_records sequentially regardless of replay speed."""
        self._ensure_open()
        applied = 0
        while applied < max_records and self._cursor < len(self._records):
            self._apply_record(self._records[self._cursor])
            self._cursor += 1
            applied += 1
        return applied

    def step_burst(self, window_s: float = 0.005) -> int:
        """Apply the next record and any immediately following records within window_s."""
        self._ensure_open()
        if self._cursor >= len(self._records):
            return 0
        first_ts = self._records[self._cursor].timestamp_s
        limit_ts = first_ts + max(0.0, float(window_s))
        applied = 0
        seen_channels: set[str] = set()
        while self._cursor < len(self._records):
            rec = self._records[self._cursor]
            if applied > 0:
                if rec.timestamp_s > limit_ts:
                    break
                if rec.record_type == RecordType.SLOT and rec.channel in seen_channels:
                    break
            self._apply_record(rec)
            if rec.record_type == RecordType.SLOT:
                seen_channels.add(rec.channel)
            self._cursor += 1
            applied += 1
        return applied

    def advance_to(self, virtual_timestamp_s: float) -> int:
        """Apply all unconsumed records whose timestamp_s <= virtual_timestamp_s."""
        self._ensure_open()
        applied = 0
        while self._cursor < len(self._records):
            rec = self._records[self._cursor]
            if rec.timestamp_s > virtual_timestamp_s:
                break
            self._apply_record(rec)
            self._cursor += 1
            applied += 1
        return applied

    def snapshot(self) -> RawSnapshot:
        self._advance_by_clock()
        return self._store.snapshot()

    def drain_events(self) -> list[RawEvent]:
        self._advance_by_clock()
        return self._store.drain_events()

    def close(self) -> None:
        self._is_open = False
        self._store.clear()

    def _ensure_open(self) -> None:
        if not self._is_open:
            raise RuntimeError("ReplayBuffer must be opened before use")

    def _advance_by_clock(self) -> None:
        self._ensure_open()
        if self.speed <= 0.0 or not self._records or self.finished:
            return
        now = self._clock()
        if self._start_real_s is None:
            self._start_real_s = now
        base_ts = self._records[0].timestamp_s
        target_ts = base_ts + (now - self._start_real_s) * self.speed
        self.advance_to(target_ts)

    def _apply_record(self, rec: RecordedRecord) -> None:
        ts = rec.timestamp_s + self._offset_s
        if rec.record_type in (RecordType.SLOT, RecordType.EVENT):
            is_event = rec.record_type == RecordType.EVENT
            self._store.put(rec.channel, rec.data, ts, is_event=is_event, seq=rec.seq)
        else:
            self._store.last_ts = ts
