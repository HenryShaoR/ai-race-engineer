"""Sampler process CLI entrypoint supporting live UDP or replay fixtures."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from racing.common.config import load_app_config
from racing.common.db import apply_migrations, connect_db
from racing.common.logging import configure_logging
from racing.sampler.buffers.replay import RecordingReader, ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the AI Race Engineer telemetry sampler.")
    parser.add_argument("--replay", type=Path, default=None, help="Optional .rec replay file")
    parser.add_argument(
        "--speed",
        type=float,
        default=0.0,
        help="Replay speed multiplier (0 = deterministic step-by-step)",
    )
    parser.add_argument("--duration", type=float, default=0.0, help="Live run duration limit (0 = until Ctrl+C)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg = load_app_config()
    logger = configure_logging(cfg.log_level, process_name="sampler")

    game_id = cfg.sampler.game_id
    db_path = cfg.db.path

    registry = default_registry()
    composite = False
    if args.replay is not None:
        header = RecordingReader(args.replay).read_header()
        recorded_game = header.game_id
        composite = header.transport == "composite"
        if recorded_game != game_id and recorded_game in registry.list_games():
            logger.info(
                "Replay was recorded with game_id=%s; using it instead of config game_id=%s",
                recorded_game,
                game_id,
            )
            game_id = recorded_game
    profile = registry.get(game_id)
    if args.replay is None:
        composite = profile.composite_enabled(cfg.sampler)
    decoder = profile.decoder(composite=composite)

    conn = connect_db(db_path, busy_timeout_ms=cfg.db.busy_timeout_ms)
    apply_migrations(conn)

    if args.replay is not None:
        logger.info(
            "Starting sampler replay (game_id=%s, db=%s, replay=%s, speed=%.2f, log_level=%s)",
            game_id,
            db_path,
            args.replay,
            args.speed,
            cfg.log_level,
        )
        buf = ReplayBuffer(args.replay, speed=args.speed)
        sampler = Sampler(
            buffer=buf,
            decoder=decoder,
            conn=conn,
            clock=lambda: buf.last_timestamp_s,
        )
        try:
            ticks = sampler.run_replay()
            logger.info("Replayed %d ticks into %s (session_id=%s)", ticks, db_path, sampler.session_id)
        finally:
            sampler.close()
            conn.close()
        return 0

    if profile.transport == "shm":
        transport_desc = "shared memory (game must run on this PC; waiting until it starts)"
        if composite:
            transport_desc += " + UDP broadcasting" if game_id == "acc" else " + AiRaceEngineer app"
    else:
        transport_desc = f"udp={cfg.sampler.udp_host}:{cfg.sampler.udp_port}"
    logger.info(
        "Starting live sampler (game_id=%s, %s, tick_hz=%.1f, db=%s, duration=%s, log_level=%s)",
        game_id,
        transport_desc,
        cfg.sampler.tick_hz,
        db_path,
        f"{args.duration:.1f}s" if args.duration > 0 else "unlimited",
        cfg.log_level,
    )
    buf = profile.build_live_buffer(cfg.sampler)
    sampler = Sampler(buffer=buf, decoder=decoder, conn=conn)
    period = 1.0 / cfg.sampler.tick_hz if cfg.sampler.tick_hz > 0 else 0.05
    start = time.monotonic()
    ticks = 0

    try:
        with buf:
            while True:
                tick_start = time.monotonic()
                sampler.tick()
                ticks += 1
                if args.duration > 0 and (tick_start - start) >= args.duration:
                    break
                elapsed = time.monotonic() - tick_start
                sleep_time = period - elapsed
                if sleep_time > 0:
                    time.sleep(sleep_time)
    except KeyboardInterrupt:
        logger.info("Sampler interrupted; shutting down cleanly.")
    finally:
        sampler.close()
        conn.close()
        logger.info("Sampler finished (%d ticks, session_id=%s)", ticks, sampler.session_id)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
