"""CLI and helpers to capture raw UDP packets or shared-memory blocks to fixture files."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from pathlib import Path
import socket
import sys
import time
from typing import Callable, Iterable

from racing.common.logging import configure_logging
from racing.sampler.buffers.replay import RecordingWriter

PacketClassifier = Callable[[bytes], tuple[str, bool]]
BlockReader = Callable[[str], bytes | None]


def _default_udp_classifier(_payload: bytes) -> tuple[str, bool]:
    return ("udp", False)


def record_udp(
    *,
    port: int,
    output_path: Path | str,
    game_id: str = "f1",
    host: str = "0.0.0.0",
    duration_s: float = 10.0,
    max_packets: int | None = None,
    classifier: PacketClassifier | None = None,
) -> int:
    """Capture incoming UDP datagrams into a binary recording file."""
    classify = classifier or _default_udp_classifier
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.settimeout(0.25)

    start = time.monotonic()
    deadline = start + duration_s if duration_s > 0 else float("inf")
    count = 0

    try:
        with RecordingWriter(output_path, game_id=game_id, transport="udp") as writer:
            while time.monotonic() < deadline:
                if max_packets is not None and count >= max_packets:
                    break
                try:
                    payload, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                now = time.monotonic() - start
                channel, is_event = classify(payload)
                count += 1
                if is_event:
                    writer.write_event(channel, payload, now, count)
                else:
                    writer.write_slot(channel, payload, now, count)
    finally:
        sock.close()

    return count


def _win32_shm_reader(block_sizes: dict[str, int]) -> BlockReader:
    """Create a read-only Windows shared-memory reader for known block sizes."""
    if sys.platform != "win32":
        raise RuntimeError("Windows shared-memory recording is only supported on Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    file_map_read = 0x0004

    class MemoryBasicInformation(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wintypes.DWORD),
            ("PartitionId", wintypes.WORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
        ]

    k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenFileMappingW.restype = wintypes.HANDLE
    k32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.VirtualQuery.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(MemoryBasicInformation),
        ctypes.c_size_t,
    ]
    k32.VirtualQuery.restype = ctypes.c_size_t
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    def read_block(name: str) -> bytes | None:
        handle = k32.OpenFileMappingW(file_map_read, False, name)
        if not handle:
            return None
        view = k32.MapViewOfFile(handle, file_map_read, 0, 0, 0)
        if not view:
            k32.CloseHandle(handle)
            return None
        try:
            mbi = MemoryBasicInformation()
            queried = k32.VirtualQuery(view, ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not queried or mbi.RegionSize == 0:
                return None
            target_size = block_sizes.get(name, mbi.RegionSize)
            if mbi.RegionSize < target_size:
                raise ValueError(
                    f"Shared memory block {name!r} smaller than expected ({mbi.RegionSize} < {target_size})"
                )
            return ctypes.string_at(view, target_size)
        finally:
            k32.UnmapViewOfFile(view)
            k32.CloseHandle(handle)

    return read_block


def record_shm(
    *,
    block_names: Iterable[str],
    output_path: Path | str,
    game_id: str = "acc",
    hz: float = 60.0,
    duration_s: float = 10.0,
    block_sizes: dict[str, int] | None = None,
    reader: BlockReader | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Poll named shared-memory blocks and record changed snapshots to a fixture file."""
    names = list(block_names)
    read_block = reader or _win32_shm_reader(block_sizes or {})
    period = 1.0 / hz if hz > 0 else 0.0
    start = time.monotonic()
    deadline = start + duration_s
    last_payloads: dict[str, bytes] = {}
    seq = 0

    with RecordingWriter(output_path, game_id=game_id, transport="shm") as writer:
        while True:
            tick_start = time.monotonic()
            if tick_start >= deadline:
                break
            rel_ts = tick_start - start
            for name in names:
                payload = read_block(name)
                if payload is None or last_payloads.get(name) == payload:
                    continue
                last_payloads[name] = payload
                seq += 1
                writer.write_slot(name, payload, rel_ts, seq)
            if period > 0:
                elapsed = time.monotonic() - tick_start
                remaining = deadline - time.monotonic()
                sleep_time = min(max(0.0, period - elapsed), max(0.0, remaining))
                if sleep_time > 0:
                    sleep_fn(sleep_time)

    return seq


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record live sim telemetry to a replay fixture.")
    subparsers = parser.add_subparsers(dest="transport", required=True)

    udp_parser = subparsers.add_parser("udp", help="Record UDP datagrams")
    udp_parser.add_argument("--game", default="f1", help="Game identifier (default: f1)")
    udp_parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    udp_parser.add_argument("--port", type=int, default=20777, help="UDP port")
    udp_parser.add_argument("--duration", type=float, default=10.0, help="Capture duration in seconds")
    udp_parser.add_argument("--max-packets", type=int, default=None, help="Optional packet cap")
    udp_parser.add_argument("-o", "--output", required=True, type=Path, help="Output .rec file")

    shm_parser = subparsers.add_parser("shm", help="Record Windows shared-memory blocks")
    shm_parser.add_argument("--game", default="acc", help="Game identifier (default: acc)")
    shm_parser.add_argument(
        "--block",
        dest="blocks",
        action="append",
        required=True,
        help="Shared memory block name (can be repeated)",
    )
    shm_parser.add_argument("--hz", type=float, default=60.0, help="Polling frequency in Hz")
    shm_parser.add_argument("--duration", type=float, default=10.0, help="Capture duration in seconds")
    shm_parser.add_argument("-o", "--output", required=True, type=Path, help="Output .rec file")

    return parser


def main(argv: list[str] | None = None) -> int:
    logger = configure_logging("INFO", process_name="record")
    args = _build_parser().parse_args(argv)

    if args.transport == "udp":
        count = record_udp(
            port=args.port,
            output_path=args.output,
            game_id=args.game,
            host=args.host,
            duration_s=args.duration,
            max_packets=args.max_packets,
        )
    else:
        count = record_shm(
            block_names=args.blocks,
            output_path=args.output,
            game_id=args.game,
            hz=args.hz,
            duration_s=args.duration,
        )

    logger.info("Recorded %d records to %s", count, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
