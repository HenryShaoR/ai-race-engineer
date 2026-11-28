"""CLI and helpers to capture raw UDP packets or shared-memory blocks to fixture files."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from typing import Callable, Iterable

from racing.common.logging import configure_logging
from racing.sampler.buffers.acc_broadcast import AccBroadcastBuffer
from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.buffers.win32_mapping import PersistentBlockReader
from racing.sampler.decoders.maps.f1 import (
    F1_HEADER_STRUCT,
    classify_f1_packet,
    parse_f1_header,
)

PacketClassifier = Callable[[bytes], tuple[str, bool]]
BlockReader = Callable[[str], bytes | None]

logger = logging.getLogger("racing.devtools.record")
_F1_GAMES = frozenset({"f1", "f1_25", "f1_26"})


def _default_udp_classifier(_payload: bytes) -> tuple[str, bool]:
    return ("udp", False)


def _classifier_for_game(game_id: str) -> PacketClassifier:
    if game_id in _F1_GAMES:
        def _classify_f1_or_fallback(payload: bytes) -> tuple[str, bool]:
            if len(payload) >= F1_HEADER_STRUCT.size:
                return classify_f1_packet(payload)
            return ("udp", False)

        return _classify_f1_or_fallback
    return _default_udp_classifier


def _log_f1_packet_progress(
    payload: bytes,
    *,
    count: int,
    is_event: bool,
    writer: RecordingWriter,
) -> None:
    if len(payload) < F1_HEADER_STRUCT.size:
        return
    hdr = parse_f1_header(payload)
    if count == 1:
        logger.info(
            "First F1 packet received: format=%d year=%d session_uid=%s session_time=%.3fs frame=%d overall_frame=%d",
            hdr.packet_format,
            hdr.game_year,
            hdr.session_uid,
            hdr.session_time,
            hdr.frame_identifier,
            hdr.overall_frame_identifier,
        )
    if is_event and len(payload) >= F1_HEADER_STRUCT.size + 4:
        code = payload[F1_HEADER_STRUCT.size : F1_HEADER_STRUCT.size + 4].decode(
            "ascii", errors="replace"
        )
        if code == "FLBK" and len(payload) >= F1_HEADER_STRUCT.size + 12:
            fb_frame, fb_time = struct.unpack_from("<If", payload, F1_HEADER_STRUCT.size + 4)
            logger.info(
                "Captured FLBK event (#%d): target_frame=%d target_session_time=%.3fs "
                "(header frame=%d overall_frame=%d session_time=%.3fs)",
                count,
                fb_frame,
                fb_time,
                hdr.frame_identifier,
                hdr.overall_frame_identifier,
                hdr.session_time,
            )
            writer.flush()
        else:
            logger.info(
                "Captured %s event (#%d) at session_time=%.3fs frame=%d",
                code,
                count,
                hdr.session_time,
                hdr.frame_identifier,
            )
    if count % 500 == 0:
        writer.flush()
        logger.info(
            "Captured %d packets (session_time=%.3fs frame=%d overall_frame=%d)",
            count,
            hdr.session_time,
            hdr.frame_identifier,
            hdr.overall_frame_identifier,
        )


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
    classify = classifier or _classifier_for_game(game_id)
    is_f1 = game_id in _F1_GAMES
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.settimeout(0.25)

    start = time.monotonic()
    deadline = start + duration_s if duration_s > 0 else float("inf")
    count = 0

    try:
        with RecordingWriter(output_path, game_id=game_id, transport="udp") as writer:
            try:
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
                    if is_f1:
                        _log_f1_packet_progress(payload, count=count, is_event=is_event, writer=writer)
                    elif count % 500 == 0:
                        writer.flush()
            except KeyboardInterrupt:
                logger.info("Capture interrupted by user after %d packets", count)
    finally:
        sock.close()

    return count


def _win32_shm_reader(block_sizes: dict[str, int] | None = None) -> BlockReader:
    """Create a persistent read-only Windows shared-memory reader."""
    del block_sizes  # whole mapping is copied; size is logged and recorded as-is
    return PersistentBlockReader()


# Default shared-memory blocks per game: channel -> Windows mapping name.
SHM_GAME_BLOCKS: dict[str, dict[str, str]] = {
    game: {
        "physics": "Local\\acpmf_physics",
        "graphics": "Local\\acpmf_graphics",
        "static": "Local\\acpmf_static",
    }
    for game in ("ac", "acc")
}
# AC: our in-game app's block (other cars); recorded when present.
AC_APP_CHANNEL = "cars"
SHM_GAME_BLOCKS["ac"][AC_APP_CHANNEL] = "Local\\acpmf_airaceengineer"
# Blocks written with a seqlock (counter odd while writing): channel -> counter offset.
_SEQLOCK_CHANNELS = {AC_APP_CHANNEL: 4}

# rFactor 2 via TheIronWolf's plugin: each block starts with mVersionUpdateBegin/End (uint32).
SHM_GAME_BLOCKS["rf2"] = {
    "telemetry": "$rFactor2SMMP_Telemetry$",
    "scoring": "$rFactor2SMMP_Scoring$",
    "rules": "$rFactor2SMMP_Rules$",
    "extended": "$rFactor2SMMP_Extended$",
}
_VERSION_BLOCK_NAMES = frozenset(SHM_GAME_BLOCKS["rf2"].values())
# Le Mans Ultimate's built-in export: one block, no counter; the game's lock mapping
# {LONG waiters; LONG busy} shows when a write is in progress (read only, never taken).
SHM_GAME_BLOCKS["lmu"] = {"data": "LMU_Data"}
# Automobilista 2: one block (Project CARS 2 layout) with a seqlock at mSequenceNumber.
SHM_GAME_BLOCKS["ams2"] = {"data": "$pcars2$"}
_SEQLOCK_NAMES = {"$pcars2$": 7320}
_GUARDS = {"LMU_Data": ("LMU_SharedMemoryLockData", 4)}


def _guard_busy(read_block: BlockReader, os_name: str) -> bool:
    """True while the block's write guard (if it has one) reports a write in progress."""
    guard = _GUARDS.get(os_name)
    if guard is None:
        return False
    name, offset = guard
    raw = read_block(name)
    return raw is not None and len(raw) >= offset + 4 and struct.unpack_from("<i", raw, offset)[0] != 0


def _wstr(data: bytes, offset: int, chars: int) -> str:
    raw = data[offset : offset + chars * 2]
    return raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]


def probe_shm(
    blocks: dict[str, str],
    *,
    reader: BlockReader | None = None,
) -> dict[str, dict[str, object]]:
    """Read each block once and describe it (size, first int, head bytes, static versions)."""
    read_block = reader or _win32_shm_reader()
    report: dict[str, dict[str, object]] = {}
    try:
        for channel, name in blocks.items():
            data = read_block(name)
            if data is None:
                report[channel] = {"name": name, "found": False}
                continue
            info: dict[str, object] = {
                "name": name,
                "found": True,
                "size": len(data),
                "int0": struct.unpack_from("<i", data, 0)[0] if len(data) >= 4 else None,
                "head_hex": data[:32].hex(),
                "nonzero_bytes": sum(1 for x in data if x),
            }
            if channel == "static":
                info["smVersion"] = _wstr(data, 0, 15)
                info["acVersion"] = _wstr(data, 30, 15)
            if name in _VERSION_BLOCK_NAMES and len(data) >= 8:
                info["versionUpdateBegin"], info["versionUpdateEnd"] = struct.unpack_from("<II", data, 0)
            if name in _GUARDS:
                info["guard_busy"] = _guard_busy(read_block, name)
            if channel == AC_APP_CHANNEL and len(data) >= 16:
                version, sequence, num_cars, focused = struct.unpack_from("<4i", data, 0)
                info.update(version=version, sequence=sequence, num_cars=num_cars, focused_car=focused)
            report[channel] = info
    finally:
        closer = getattr(read_block, "close", None)
        if closer is not None and reader is None:
            closer()
    return report


def record_shm(
    *,
    block_names: Iterable[str] | dict[str, str],
    output_path: Path | str,
    game_id: str = "acc",
    hz: float = 60.0,
    duration_s: float = 10.0,
    block_sizes: dict[str, int] | None = None,
    reader: BlockReader | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    broadcast: AccBroadcastBuffer | None = None,
) -> int:
    """Poll named shared-memory blocks and record changed snapshots to a fixture file.

    With ``broadcast`` (ACC), every broadcasting datagram is recorded into the same file as
    well, and the header transport is ``composite``. ``duration_s <= 0`` records until Ctrl+C.
    """
    if isinstance(block_names, dict):
        channels = dict(block_names)  # channel -> OS name
    else:
        channels = {n: n for n in block_names}  # legacy: channel == OS name
    read_block = reader or _win32_shm_reader(block_sizes or {})
    period = 1.0 / hz if hz > 0 else 0.0
    start = time.monotonic()
    deadline = start + duration_s if duration_s > 0 else float("inf")
    last_payloads: dict[str, bytes] = {}
    seq = 0
    udp_datagrams = 0
    lock = threading.Lock()  # the broadcast hook writes from its own thread

    missing_logged: set[str] = set()
    # "composite": a second source next to the game's own blocks (ACC broadcast, AC app).
    transport = "composite" if broadcast is not None or AC_APP_CHANNEL in channels else "shm"
    try:
        with RecordingWriter(output_path, game_id=game_id, transport=transport) as writer:

            def on_datagram(channel: str, is_event: bool, data: bytes, _ts: float) -> None:
                nonlocal seq, udp_datagrams
                with lock:
                    seq += 1
                    udp_datagrams += 1
                    rel = time.monotonic() - start
                    if is_event:
                        writer.write_event(channel, data, rel, seq)
                    else:
                        writer.write_slot(channel, data, rel, seq)
                    if udp_datagrams == 1:
                        logger.info("First ACC broadcasting datagram recorded (%s)", channel)
                    if seq % 500 == 0:
                        writer.flush()

            if broadcast is not None:
                broadcast.on_datagram = on_datagram
                broadcast.open()
            try:
                while True:
                    tick_start = time.monotonic()
                    if tick_start >= deadline:
                        break
                    rel_ts = tick_start - start
                    for channel, os_name in channels.items():
                        if _guard_busy(read_block, os_name):
                            continue  # the game is writing: take the next copy
                        payload = read_block(os_name)
                        if payload is not None and _guard_busy(read_block, os_name):
                            continue
                        if payload is None:
                            if channel not in missing_logged:
                                missing_logged.add(channel)
                                logger.warning("Block %s not available yet (game not running?)", os_name)
                            continue
                        if channel in missing_logged:
                            missing_logged.discard(channel)
                        limit = (block_sizes or {}).get(channel)
                        if channel not in last_payloads:
                            logger.info("Block %s (%s) first read: %d bytes", channel, os_name, len(payload))
                            if limit is not None and any(payload[limit:]):
                                logger.warning(
                                    "Block %s has non-zero data beyond %d bytes; raise --max-bytes",
                                    channel,
                                    limit,
                                )
                        if limit is not None:
                            payload = payload[:limit]
                        if os_name in _VERSION_BLOCK_NAMES and len(payload) >= 8:
                            begin, end = struct.unpack_from("<II", payload, 0)
                            if begin != end:
                                continue  # the plugin is mid-write: take the next copy
                        seq_offset = _SEQLOCK_CHANNELS.get(channel, _SEQLOCK_NAMES.get(os_name))
                        if seq_offset is not None and len(payload) >= seq_offset + 4:
                            if struct.unpack_from("<i", payload, seq_offset)[0] % 2:
                                continue  # the app is mid-write: take the next copy
                        if last_payloads.get(channel) == payload:
                            continue
                        last_payloads[channel] = payload
                        with lock:
                            seq += 1
                            writer.write_slot(channel, payload, rel_ts, seq)
                            if seq % 500 == 0:
                                writer.flush()
                    if period > 0:
                        elapsed = time.monotonic() - tick_start
                        remaining = deadline - time.monotonic()
                        sleep_time = min(max(0.0, period - elapsed), max(0.0, remaining))
                        if sleep_time > 0:
                            sleep_fn(sleep_time)
            except KeyboardInterrupt:
                logger.info("Capture interrupted by user after %d records", seq)
            finally:
                if broadcast is not None:
                    broadcast.close()
                    broadcast.on_datagram = None
                    if udp_datagrams == 0:
                        logger.warning(
                            "No ACC broadcasting data was recorded. Check updListenerPort in "
                            "broadcasting.json, and restart ACC after changing it."
                        )
                    else:
                        logger.info("Recorded %d broadcasting datagrams", udp_datagrams)
    finally:
        closer = getattr(read_block, "close", None)
        if closer is not None and reader is None:
            closer()

    return seq


def probe_broadcast(buffer: AccBroadcastBuffer, *, wait_s: float = 5.0) -> dict[str, object]:
    """Register with ACC's broadcasting API and summarise what it sends within ``wait_s``."""
    from racing.sampler.decoders.maps.acc_broadcast import (
        BroadcastParseError,
        CarUpdate,
        EntryList,
        RealtimeUpdate,
        TrackData,
        parse_message,
    )

    seen: dict[str, object] = {}
    cars: set[int] = set()

    def on_datagram(_channel: str, _is_event: bool, data: bytes, _ts: float) -> None:
        try:
            msg = parse_message(data)
        except BroadcastParseError:
            return
        if isinstance(msg, TrackData):
            seen["track"] = {"name": msg.track_name, "meters": msg.track_meters}
        elif isinstance(msg, EntryList):
            seen["entry_list_cars"] = len(msg.car_indices)
        elif isinstance(msg, RealtimeUpdate):
            seen["session"] = {
                "index": msg.session_index,
                "type": msg.session_type,
                "phase": msg.phase,
                "focused_car_index": msg.focused_car_index,
            }
        elif isinstance(msg, CarUpdate):
            cars.add(msg.car_index)

    buffer.on_datagram = on_datagram
    buffer.open()
    try:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            time.sleep(0.1)
            if buffer.registered and "track" in seen and "session" in seen and cars:
                time.sleep(0.5)  # let the remaining car updates of this round arrive
                break
    finally:
        buffer.close()
        buffer.on_datagram = None
    reg = buffer.registration
    return {
        "address": f"{buffer.address[0]}:{buffer.address[1]}",
        "answered": reg is not None,
        "registered": bool(reg and reg.success),
        "readonly": reg.readonly if reg else None,
        "error": (reg.error or None) if reg else None,
        **seen,
        "cars_updating": len(cars),
    }


def _broadcast_buffer_from_config() -> AccBroadcastBuffer:
    from racing.common.config import load_app_config
    from racing.sampler.registry import build_acc_broadcast_buffer

    return build_acc_broadcast_buffer(load_app_config().sampler)


def _acc_player_car_id() -> int | None:
    from racing.sampler.decoders.maps.ac_structs import ACC_STRUCTS, parse_block

    reader = PersistentBlockReader()
    try:
        data = reader(SHM_GAME_BLOCKS["acc"]["graphics"])
    finally:
        reader.close()
    return int(parse_block(ACC_STRUCTS["graphics"], data).playerCarID) if data else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record live sim telemetry to a replay fixture.")
    subparsers = parser.add_subparsers(dest="transport", required=True)

    udp_parser = subparsers.add_parser("udp", help="Record UDP datagrams")
    udp_parser.add_argument("--game", default="f1", help="Game identifier (default: f1)")
    udp_parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    udp_parser.add_argument("--port", type=int, default=20777, help="UDP port")
    udp_parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Capture duration in seconds (0 = run until Ctrl+C)",
    )
    udp_parser.add_argument("--max-packets", type=int, default=None, help="Optional packet cap")
    udp_parser.add_argument("-o", "--output", required=True, type=Path, help="Output .rec file")

    shm_parser = subparsers.add_parser("shm", help="Record Windows shared-memory blocks")
    shm_parser.add_argument("--game", default="acc", help="Game identifier: ac, acc, rf2, lmu or ams2 (default: acc)")
    shm_parser.add_argument(
        "--block",
        dest="blocks",
        action="append",
        default=None,
        help="Override: CHANNEL=NAME (repeatable). Defaults to the game's standard blocks",
    )
    shm_parser.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help="Keep only the first N bytes of each block (default: the game's struct size per block)",
    )
    shm_parser.add_argument(
        "--no-app", action="store_true", help="AC: skip the AiRaceEngineer app block (other cars)"
    )
    shm_parser.add_argument("--hz", type=float, default=60.0, help="Polling frequency in Hz")
    shm_parser.add_argument(
        "--duration", type=float, default=10.0, help="Capture duration in seconds (0 = until Ctrl+C)"
    )
    shm_parser.add_argument("-o", "--output", required=True, type=Path, help="Output .rec file")

    acc_parser = subparsers.add_parser(
        "acc", help="Record ACC shared memory plus the UDP broadcasting API into one file"
    )
    acc_parser.add_argument("--hz", type=float, default=60.0, help="Shared-memory polling frequency in Hz")
    acc_parser.add_argument(
        "--duration", type=float, default=0.0, help="Capture duration in seconds (0 = run until Ctrl+C)"
    )
    acc_parser.add_argument(
        "--no-broadcast", action="store_true", help="Shared memory only (same as 'shm --game acc')"
    )
    acc_parser.add_argument("-o", "--output", required=True, type=Path, help="Output .rec file")

    probe_parser = subparsers.add_parser("probe", help="Print size/version info for the game's shm blocks")
    probe_parser.add_argument("--game", default="acc", help="Game identifier: ac, acc, rf2, lmu or ams2")
    probe_parser.add_argument(
        "--no-broadcast", action="store_true", help="ACC: skip the UDP broadcasting check"
    )

    return parser


def _resolve_blocks(game: str, overrides: list[str] | None) -> dict[str, str]:
    if overrides:
        out: dict[str, str] = {}
        for item in overrides:
            channel, sep, name = item.partition("=")
            if not sep:
                raise SystemExit(f"--block must look like CHANNEL=NAME, got {item!r}")
            out[channel] = name
        return out
    if game not in SHM_GAME_BLOCKS:
        raise SystemExit(f"No default blocks for game {game!r} (known: {sorted(SHM_GAME_BLOCKS)})")
    return dict(SHM_GAME_BLOCKS[game])


def _rf2_family_sizes(game: str) -> dict[str, int]:
    """Bytes the rF2/LMU decoders use per channel (the mappings are page-rounded)."""
    from racing.sampler.decoders.maps.rf2_structs import LMU_BUILTIN_LAYOUT, RF2_PLUGIN_LAYOUT

    if game == "rf2":
        return {"telemetry": RF2_PLUGIN_LAYOUT.telemetry_size, "scoring": RF2_PLUGIN_LAYOUT.scoring_size}
    if game == "lmu":
        return {"data": LMU_BUILTIN_LAYOUT.scoring_size}
    if game == "ams2":
        from racing.sampler.decoders.maps.ams2_structs import SHARED_MEMORY_SIZE

        return {"data": SHARED_MEMORY_SIZE}
    return {}


def _block_sizes(game: str, blocks: dict[str, str], max_bytes: int | None) -> dict[str, int] | None:
    """Per-channel byte limits: explicit --max-bytes, else the game's struct sizes, else whole mapping."""
    if max_bytes is not None:
        return {ch: max_bytes for ch in blocks}
    from racing.sampler.decoders.maps.ac_structs import AC_STRUCTS, ACC_STRUCTS

    from racing.sampler.decoders.maps.ac_structs import AcAppBlock

    structs = {"ac": {**AC_STRUCTS, AC_APP_CHANNEL: AcAppBlock}, "acc": ACC_STRUCTS}.get(game)
    if structs is None:
        rf2_family = _rf2_family_sizes(game)
        return {ch: rf2_family[ch] for ch in blocks if ch in rf2_family} or None
    return {ch: ctypes.sizeof(structs[ch]) for ch in blocks if ch in structs}


def main(argv: list[str] | None = None) -> int:
    logger = configure_logging("INFO", process_name="record")
    args = _build_parser().parse_args(argv)

    if args.transport == "udp":
        logger.info(
            "Listening for UDP packets on %s:%d (game=%s) -> %s (press Ctrl+C to stop)...",
            args.host,
            args.port,
            args.game,
            args.output,
        )
        count = record_udp(
            port=args.port,
            output_path=args.output,
            game_id=args.game,
            host=args.host,
            duration_s=args.duration,
            max_packets=args.max_packets,
        )
    elif args.transport == "probe":
        import json

        shm_report = probe_shm(_resolve_blocks(args.game, None))
        ok = all(v.get("found") for v in shm_report.values())
        report: dict[str, object] = dict(shm_report)
        if args.game == "acc" and not args.no_broadcast:
            broadcast = probe_broadcast(_broadcast_buffer_from_config())
            if shm_report.get("graphics", {}).get("found"):
                broadcast["shm_player_car_id"] = _acc_player_car_id()
            report["broadcast"] = broadcast
            ok = ok and bool(broadcast["registered"])
        print(json.dumps(report, indent=2))
        return 0 if ok else 1
    elif args.transport == "acc":
        blocks = _resolve_blocks("acc", None)
        logger.info(
            "Recording ACC shared memory%s -> %s (press Ctrl+C to stop)...",
            "" if args.no_broadcast else " + UDP broadcasting",
            args.output,
        )
        count = record_shm(
            block_names=blocks,
            block_sizes=_block_sizes("acc", blocks, None),
            output_path=args.output,
            game_id="acc",
            hz=args.hz,
            duration_s=args.duration,
            broadcast=None if args.no_broadcast else _broadcast_buffer_from_config(),
        )
    else:
        blocks = _resolve_blocks(args.game, args.blocks)
        if args.no_app:
            blocks.pop(AC_APP_CHANNEL, None)
        if args.game in ("lmu", "rf2") and args.hz > 20:
            # Recordings are uncompressed and these blocks are 240-325 KB, changing every frame.
            logger.warning("%s blocks are large: %.0f Hz records roughly %.0f MB/s; consider --hz 10",
                           args.game, args.hz, args.hz * (0.33 if args.game == "lmu" else 0.32))
        count = record_shm(
            block_names=blocks,
            block_sizes=_block_sizes(args.game, blocks, args.max_bytes),
            output_path=args.output,
            game_id=args.game,
            hz=args.hz,
            duration_s=args.duration,
        )

    logger.info("Recorded %d records to %s", count, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
