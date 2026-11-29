"""Sampler process CLI entrypoint supporting live UDP or replay fixtures."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from racing.common.config import load_app_config
from racing.common.db import apply_migrations, connect_db
from racing.common.logging import configure_logging
from racing.common.process import install_graceful_shutdown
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
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path (default: db.path from config)")
    parser.add_argument(
        "--wall-clock",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Shift replay timestamps to start at the current time so a live agent can follow the replay "
        "(default: on when --speed > 0)",
    )
    return parser


def _run_replay(sampler: Sampler, period_s: float) -> int | None:
    """Run the replay to the end; None when it was interrupted (Ctrl+C or Ctrl+Break)."""
    try:
        return sampler.run_replay(period_s=period_s)
    except KeyboardInterrupt:
        return None


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0915
    install_graceful_shutdown()
    args = _build_parser().parse_args(argv)
    cfg = load_app_config()
    logger = configure_logging(cfg.log_level, process_name="sampler")

    game_id = cfg.sampler.game_id
    db_path = args.db if args.db is not None else cfg.db.path
    period = 1.0 / cfg.sampler.tick_hz if cfg.sampler.tick_hz > 0 else 0.05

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
    spec = registry.get(game_id)
    if args.replay is None:
        composite = spec.composite_enabled(cfg.sampler)
    decoder = spec.decoder(composite=composite)

    conn = connect_db(db_path, busy_timeout_ms=cfg.db.busy_timeout_ms)
    apply_migrations(conn)

    if args.replay is not None:
        wall_clock = args.wall_clock if args.wall_clock is not None else args.speed > 0
        logger.info(
            "Starting sampler replay (game_id=%s, db=%s, replay=%s, speed=%.2f, wall_clock=%s, log_level=%s)",
            game_id,
            db_path,
            args.replay,
            args.speed,
            wall_clock,
            cfg.log_level,
        )
        buf = ReplayBuffer(args.replay, speed=args.speed, wall_clock=wall_clock)
        sampler = Sampler(
            buffer=buf,
            decoder=decoder,
            conn=conn,
            clock=lambda: buf.last_timestamp_s,
        )
        try:
            ticks = _run_replay(sampler, period)
            if ticks is None:
                logger.info("Sampler replay interrupted; shutting down cleanly.")
            else:
                logger.info("Replayed %d ticks into %s (session_id=%s)", ticks, db_path, sampler.session_id)
        finally:
            sampler.close()
            conn.close()
        return 0

    transport_desc = spec.describe_live(cfg.sampler)
    logger.info(
        "Starting live sampler (game_id=%s, %s, tick_hz=%.1f, db=%s, duration=%s, log_level=%s)",
        game_id,
        transport_desc,
        cfg.sampler.tick_hz,
        db_path,
        f"{args.duration:.1f}s" if args.duration > 0 else "unlimited",
        cfg.log_level,
    )
    buf = spec.build_live_buffer(cfg.sampler)
    sampler = Sampler(buffer=buf, decoder=decoder, conn=conn)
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
