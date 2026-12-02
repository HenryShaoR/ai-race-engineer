"""CLI harness for calling tools, listing provider schemas, and polling events."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.audio import (
    AudioIO,
    CalloutLibrary,
    MemoryAudioOutputStream,
    PushToTalk,
)
from racing.app.agent.voice import FakeVoiceBackend, VoiceBackend, build_voice_backend
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.app.harness.registry import ToolSchema
from racing.app.harness.repositories.sqlite import SqliteRaceRepository
from racing.common.config import VoiceStrategy, load_app_config
from racing.common.db import apply_migrations, connect_db
from racing.common.logging import configure_logging
from racing.common.process import install_graceful_shutdown
from racing.common.units import ms_to_s
from racing.sampler.buffers.replay import RecordingReader, ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

logger = logging.getLogger("racing.cli.harness")


def _parse_arg_pair(raw: str) -> tuple[str, Any]:
    if "=" not in raw:
        raise ValueError(f"Expected key=value for --arg, got: {raw!r}")
    key, val_str = raw.split("=", 1)
    key = key.strip()
    if not key:
        raise ValueError(f"Empty key in --arg: {raw!r}")
    try:
        parsed_val = json.loads(val_str)
    except json.JSONDecodeError:
        parsed_val = val_str
    return key, parsed_val


def _parse_mute_spec(raw: str) -> tuple[str, int]:
    if ":" not in raw:
        raise ValueError(f"Expected EVENT_TYPE:LAPS for --mute, got: {raw!r}")
    event_type, laps_str = raw.split(":", 1)
    event_type = event_type.strip()
    laps = int(laps_str.strip())
    if not event_type or laps <= 0:
        raise ValueError(f"Invalid --mute spec: {raw!r}")
    return event_type, laps


def _latest_db_timestamp(conn: sqlite3.Connection) -> float | None:
    repo = SqliteRaceRepository(conn)
    snapshots = repo.current_all()
    if snapshots:
        return max(snap.updated_at for snap in snapshots.values())
    hb = repo.heartbeat()
    return hb.updated_at if hb is not None else None


def _apply_subscription_overrides(
    harness: LocalHarness,
    *,
    subscribe: list[str],
    unsubscribe: list[str],
    mute: list[tuple[str, int]],
) -> None:
    for ev_type in subscribe:
        res = harness.call("subscribe", {"event_type": ev_type})
        if not res.available:
            raise RuntimeError(res.reason or f"Failed to subscribe to '{ev_type}'")
    for ev_type in unsubscribe:
        res = harness.call("unsubscribe", {"event_type": ev_type})
        if not res.available:
            raise RuntimeError(res.reason or f"Failed to unsubscribe from '{ev_type}'")
    for ev_type, laps in mute:
        res = harness.call("mute_for", {"event_type": ev_type, "laps": laps})
        if not res.available:
            raise RuntimeError(res.reason or f"Failed to mute '{ev_type}'")


def _format_event(ev: EventRecord) -> dict[str, Any]:
    return ev.to_dict()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI Race Engineer Phase 2 CLI Harness (tools, call, events)."
    )
    parser.add_argument("--replay", type=Path, default=None, help="Optional .rec replay file")
    parser.add_argument("--max-ticks", type=int, default=None, help="Maximum replay ticks to step")
    parser.add_argument(
        "--as-of-latest",
        action="store_true",
        help="Anchor harness clock to latest DB timestamp instead of wall clock",
    )
    parser.add_argument(
        "--wall-clock",
        action="store_true",
        help="Use wall clock even when running against a .rec replay",
    )
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument(
        "--db", type=Path, default=None, help="SQLite database path (default: db.path from config; not with --replay)"
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    tools_p = subparsers.add_parser("tools", help="List available tools for the active session")
    tools_p.add_argument(
        "--provider",
        default=ToolSchema.CANONICAL.value,
        choices=[s.value for s in ToolSchema],
        help="Function-calling schema format",
    )

    call_p = subparsers.add_parser("call", help="Invoke a harness tool by name")
    call_p.add_argument("tool_name", help="Tool name (e.g. get_race_summary)")
    call_p.add_argument("--args", dest="args_json", default=None, help="JSON object of tool arguments")
    call_p.add_argument(
        "--arg",
        dest="arg_pairs",
        action="append",
        default=[],
        help="Key=value argument pair (repeatable)",
    )

    events_p = subparsers.add_parser("events", help="Poll filtered events from EventFeed")
    events_p.add_argument("--follow", action="store_true", help="Keep polling until interrupted or duration expires")
    events_p.add_argument("--duration", type=float, default=0.0, help="Live poll duration in seconds (0 = single poll unless --follow)")
    events_p.add_argument("--poll-ms", type=int, default=100, help="Polling interval in milliseconds")
    events_p.add_argument("--subscribe", action="append", default=[], help="Subscribe to event type before polling")
    events_p.add_argument("--unsubscribe", action="append", default=[], help="Unsubscribe from event type before polling")
    events_p.add_argument("--mute", action="append", default=[], help="Mute event type as TYPE:LAPS before polling")

    agent_p = subparsers.add_parser("agent", help="Run the Phase 3 voice race engineer agent")
    agent_p.add_argument(
        "--fake",
        action="store_true",
        help="Use offline FakeVoiceBackend + in-memory audio output instead of live realtime API",
    )
    agent_p.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Optional run duration in seconds (0 = until Ctrl+C)",
    )
    return parser


def _print_events(events: list[EventRecord], *, as_json: bool) -> None:
    if as_json:
        for ev in events:
            print(json.dumps(_format_event(ev)), flush=True)
        return
    for ev in events:
        print(
            f"[#{ev.id if ev.id is not None else 'synth'}] {ev.type} "
            f"(p={ev.priority}, critical={ev.critical}, lap={ev.lap}, "
            f"created_at={ev.created_at:.3f}): {ev.payload}",
            flush=True,
        )


def main(argv: list[str] | None = None) -> int:
    install_graceful_shutdown()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.db is not None and args.replay is not None:
        parser.error("--db cannot be combined with --replay (a replay runs in an in-memory database)")
    cfg = load_app_config()
    configure_logging(cfg.log_level, process_name="app")
    if args.db is not None:
        cfg.db.path = args.db
    db_target: Path | str = ":memory:" if args.replay is not None else cfg.db.path
    conn = connect_db(db_target, busy_timeout_ms=cfg.db.busy_timeout_ms)
    apply_migrations(conn)
    try:
        if args.replay is not None:
            return _run_replay(cfg, args, conn)
        return _run_live(cfg, args, conn)
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


def _subscription_overrides(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "subscribe": list(args.subscribe),
        "unsubscribe": list(args.unsubscribe),
        "mute": [_parse_mute_spec(m) for m in args.mute],
    }


def _print_event_list(events: list[EventRecord], *, as_json: bool, empty: str) -> None:
    if as_json:
        print(json.dumps([_format_event(ev) for ev in events], indent=2))
    elif events:
        _print_events(events, as_json=False)
    else:
        print(empty)


# ---------------------------------------------------------------------- replay mode


def _run_replay(cfg: Any, args: argparse.Namespace, conn: Any) -> int:
    """Replay the recording into an in-memory DB, then run the command against it."""
    registry = default_registry()
    header = RecordingReader(args.replay).read_header()
    game_id = header.game_id if header.game_id in registry.list_games() else cfg.sampler.game_id
    decoder = registry.get(game_id).decoder(composite=header.transport == "composite")
    buf = ReplayBuffer(args.replay, speed=0.0)
    sampler = Sampler(buffer=buf, decoder=decoder, conn=conn, clock=lambda: buf.last_timestamp_s)
    clock_fn: Callable[[], float] = time.time if args.wall_clock else (lambda: buf.last_timestamp_s)

    if args.command == "events":
        harness = LocalHarness.from_db(conn, clock=clock_fn, initial_cursor=0)
        try:
            return _replay_events(args, sampler, buf, harness)
        finally:
            harness.close()

    sampler.run_replay(max_ticks=args.max_ticks)
    harness = LocalHarness.from_db(conn, clock=clock_fn, initial_cursor=0 if args.command == "agent" else None)
    try:
        if args.command == "agent":
            return _run_agent_command(cfg, args, harness)
        return _execute_single_command(args, harness)
    finally:
        harness.close()


def _replay_events(args: argparse.Namespace, sampler: Sampler, buf: ReplayBuffer, harness: LocalHarness) -> int:
    """Step the replay and print events as they appear (subscription overrides once a session exists)."""
    overrides = _subscription_overrides(args)
    overrides_applied = False
    collected: list[EventRecord] = []
    ticks = 0
    with buf:
        while args.max_ticks is None or ticks < args.max_ticks:
            if buf.step_burst() == 0:
                break
            sampler.tick()
            ticks += 1
            if not overrides_applied and sampler.session_id is not None:
                _apply_subscription_overrides(harness, **overrides)
                overrides_applied = True
            batch = harness.poll_events()
            if batch:
                collected.extend(batch)
                if not args.json:
                    _print_events(batch, as_json=False)
            if buf.finished:
                break
    if args.json:
        print(json.dumps([_format_event(ev) for ev in collected], indent=2))
    elif not collected:
        print(f"No matching events across {ticks} replayed ticks.")
    return 0


# ---------------------------------------------------------------------- live / existing database


def _run_live(cfg: Any, args: argparse.Namespace, conn: Any) -> int:
    clock_fn: Callable[[], float] = time.time
    if args.as_of_latest:
        latest_ts = _latest_db_timestamp(conn)
        if latest_ts is not None:
            clock_fn = lambda ts=latest_ts: ts  # noqa: E731

    if args.command == "events":
        follow = args.follow or args.duration > 0
        initial_cursor = 0 if (args.as_of_latest or not follow) else None
        harness = LocalHarness.from_db(conn, clock=clock_fn, initial_cursor=initial_cursor)
        try:
            overrides = _subscription_overrides(args)
            if any(overrides.values()):
                _apply_subscription_overrides(harness, **overrides)
            if not follow:
                _print_event_list(harness.poll_events(), as_json=args.json, empty="No matching events.")
                return 0
            return _follow_events(args, harness)
        finally:
            harness.close()

    harness = LocalHarness.from_db(conn, clock=clock_fn)
    try:
        if args.command == "agent":
            return _run_agent_command(cfg, args, harness)
        return _execute_single_command(args, harness)
    finally:
        harness.close()


def _follow_events(args: argparse.Namespace, harness: LocalHarness) -> int:
    """Poll until Ctrl+C or ``--duration``; with ``--json`` and a duration, print them all at the end."""
    poll_s = max(0.01, ms_to_s(args.poll_ms))
    timed = args.duration > 0.0
    start = time.monotonic()
    collected: list[EventRecord] = []
    try:
        while True:
            events = harness.poll_events()
            if events:
                if not args.json or not timed:
                    _print_events(events, as_json=args.json)
                collected.extend(events)
            if timed and (time.monotonic() - start) >= args.duration:
                break
            time.sleep(poll_s)
    except KeyboardInterrupt:
        pass
    if args.json and timed:
        print(json.dumps([_format_event(ev) for ev in collected], indent=2))
    return 0


def describe_voice_backend(cfg: Any, *, fake: bool) -> tuple[str, str]:
    if fake:
        return "fake", "FakeVoiceBackend"
    if cfg.voice.strategy == VoiceStrategy.TURN_BASED:
        tb = cfg.voice.turn_based
        level = 3 if tb.llm.emits_audio else (2 if tb.llm.accepts_audio else 1)
        stt_desc = (
            "skipped(audio-in)"
            if tb.llm.accepts_audio
            else (tb.stt.provider if tb.stt is not None else "none")
        )
        tts_desc = (
            "skipped(audio-out)"
            if tb.llm.emits_audio
            else (tb.tts.provider if tb.tts is not None else "none")
        )
        parts = [f"level={level}", f"stt={stt_desc}"]
        if tb.history_stt is not None or level >= 2:
            hist_desc = tb.history_stt.provider if tb.history_stt is not None else "none"
            parts.append(f"history_stt={hist_desc}")
        llm_desc = f"{tb.llm.provider}/{tb.llm.model}"
        if tb.llm.emits_audio and tb.llm.voice:
            llm_desc = f"{llm_desc}(voice={tb.llm.voice})"
        parts.append(f"llm={llm_desc}")
        parts.append(f"tts={tts_desc}")
        return "turn_based", ", ".join(parts)
    return "realtime", f"{cfg.voice.realtime.provider}/{cfg.voice.realtime.model}"


def _run_agent_command(cfg: Any, args: argparse.Namespace, harness: LocalHarness) -> int:
    callouts = CalloutLibrary(cfg.voice.audio.callouts_dir)
    missing_wavs = callouts.missing_wav_files()
    mode, model_desc = describe_voice_backend(cfg, fake=args.fake)
    logger.info(
        "Starting voice agent (mode=%s, backend=%s, db=%s, ptt_source=%s, key=%s, "
        "wheel_button=%s, input=%s, output=%s, rate=%dHz, log_level=%s)",
        mode,
        model_desc,
        cfg.db.path if args.replay is None else f"replay:{args.replay}",
        cfg.voice.push_to_talk.source,
        cfg.voice.push_to_talk.key_binding,
        cfg.voice.push_to_talk.wheel_button,
        cfg.voice.audio.input_device,
        cfg.voice.audio.output_device,
        cfg.voice.audio.sample_rate_hz,
        cfg.log_level,
    )
    if missing_wavs:
        logger.warning(
            "Callouts dir '%s' is missing WAV files (using fallback chimes): %s",
            cfg.voice.audio.callouts_dir,
            missing_wavs,
        )
    else:
        logger.info("Loaded all standard callout WAV files from '%s'", cfg.voice.audio.callouts_dir)

    if args.fake:
        audio_io = AudioIO(cfg.voice.audio, output_stream=MemoryAudioOutputStream())
        backend: VoiceBackend = FakeVoiceBackend(harness, audio_io)
    else:
        audio_io = AudioIO(cfg.voice.audio)
        backend = build_voice_backend(cfg, harness=harness, audio_io=audio_io)

    ptt = PushToTalk(cfg.voice.push_to_talk, audio_stream=audio_io.input_stream)
    agent = RaceEngineerAgent(
        harness=harness,
        backend=backend,
        audio_io=audio_io,
        ptt=ptt,
        callouts=callouts,
        game_id=cfg.sampler.game_id,
    )
    duration_s = args.duration if args.duration > 0 else None

    async def _runner() -> None:
        try:
            await agent.run(duration_s=duration_s)
        finally:
            await agent.stop()

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        logger.info("Voice agent interrupted; shutting down.")
    else:
        logger.info("Voice agent stopped (completed_turns=%d).", len(agent.completed_turns))
    return 0


def _execute_single_command(args: argparse.Namespace, harness: LocalHarness) -> int:
    if args.command == "tools":
        defs = harness.list_tools(provider=args.provider)
        if args.json:
            print(json.dumps(defs, indent=2))
        else:
            print(f"Available tools ({len(defs)}, provider={args.provider}):")
            for item in defs:
                if args.provider == ToolSchema.OPENAI:
                    fn = item["function"]
                    name = fn["name"]
                    desc = fn["description"]
                else:
                    name = item["name"]
                    desc = item["description"]
                print(f"  - {name}: {desc}")
        return 0

    if args.command == "call":
        call_args: dict[str, Any] = {}
        if args.args_json is not None:
            loaded = json.loads(args.args_json)
            if not isinstance(loaded, dict):
                raise ValueError("--args must decode to a JSON object")
            call_args.update(loaded)
        for pair in args.arg_pairs:
            k, v = _parse_arg_pair(pair)
            call_args[k] = v

        result = harness.call(args.tool_name, call_args)
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            status = "AVAILABLE" if result.available else "UNAVAILABLE"
            print(f"{args.tool_name}: {status} (data_age={result.data_age})")
            if result.reason:
                print(f"  reason: {result.reason}")
            if result.data is not None:
                print(json.dumps(result.data, indent=2))
        return 0 if result.available else 2

    raise ValueError(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
