"""CLI and helpers to inspect and replay recorded telemetry fixtures."""

from __future__ import annotations

import argparse
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.buffers.replay import (
    RecordingHeader,
    RecordingReader,
    RecordType,
    ReplayBuffer,
)


@dataclass(frozen=True)
class RecordingSummary:
    """Summary statistics for a telemetry recording file."""

    header: RecordingHeader
    record_count: int
    slot_count: int
    event_count: int
    duration_s: float
    channels: dict[str, int]


def inspect_recording(path: Path | str) -> RecordingSummary:
    """Read a recording file and return channel counts and duration metadata."""
    reader = RecordingReader(path)
    header, records = reader.read_all()

    slot_count = 0
    event_count = 0
    channels: Counter[str] = Counter()
    for rec in records:
        channels[rec.channel] += 1
        if rec.record_type == RecordType.SLOT:
            slot_count += 1
        elif rec.record_type == RecordType.EVENT:
            event_count += 1

    duration_s = (
        max(0.0, records[-1].timestamp_s - records[0].timestamp_s) if records else 0.0
    )
    return RecordingSummary(
        header=header,
        record_count=len(records),
        slot_count=slot_count,
        event_count=event_count,
        duration_s=duration_s,
        channels=dict(channels),
    )


def replay_recording(
    path: Path | str,
    *,
    speed: float = 1.0,
    poll_hz: float = 60.0,
    on_snapshot: Callable[[RawSnapshot], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Stream a recording through ReplayBuffer and invoke an optional callback per tick."""
    period = 1.0 / poll_hz if poll_hz > 0 else 0.0
    ticks = 0

    with ReplayBuffer(path, speed=speed, clock=clock) as buf:
        while True:
            if speed <= 0.0:
                applied = buf.step(1)
                snap = buf.snapshot()
                if applied == 0 and not snap.events:
                    break
            else:
                snap = buf.snapshot()

            ticks += 1
            if on_snapshot is not None:
                on_snapshot(snap)

            if buf.finished:
                break
            if speed > 0.0 and period > 0.0:
                sleep_fn(period)

    return ticks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect or replay recorded telemetry fixtures.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="Print recording summary")
    inspect_parser.add_argument("path", type=Path, help="Path to .rec recording file")

    play_parser = subparsers.add_parser("play", help="Replay recording at target speed")
    play_parser.add_argument("path", type=Path, help="Path to .rec recording file")
    play_parser.add_argument("--speed", type=float, default=1.0, help="Speed multiplier (0 = step)")
    play_parser.add_argument("--hz", type=float, default=60.0, help="Snapshot poll rate in Hz")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "inspect":
        summary = inspect_recording(args.path)
        print(f"game_id={summary.header.game_id} transport={summary.header.transport}")
        print(
            f"records={summary.record_count} slots={summary.slot_count} "
            f"events={summary.event_count} duration_s={summary.duration_s:.3f}"
        )
        for channel, count in sorted(summary.channels.items()):
            print(f"  {channel}: {count}")
        return 0

    ticks = replay_recording(args.path, speed=args.speed, poll_hz=args.hz)
    print(f"Replayed {ticks} snapshots from {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
