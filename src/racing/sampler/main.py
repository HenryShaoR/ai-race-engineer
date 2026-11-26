"""Sampler process CLI entrypoint supporting live UDP or replay fixtures."""

from __future__ import annotations

import argparse
from pathlib import Path
import time

from racing.common.config import load_config
from racing.common.db import apply_migrations, connect_db
from racing.common.logging import configure_logging
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the AI Race Engineer telemetry sampler.")
    parser.add_argument("--config", type=Path, default=None, help="Optional TOML/YAML config path")
    parser.add_argument("--game", default=None, help="Game ID (default from config, e.g. f1, f1_25, f1_26)")
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path override")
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
    cfg = load_config(args.config)
    logger = configure_logging(cfg.log_level, process_name="sampler")

    game_id = args.game or cfg.sampler.game_id
    db_path = args.db or cfg.db.path

    registry = default_registry()
    profile = registry.get(game_id)
    decoder = profile.build_decoder()

    conn = connect_db(db_path, busy_timeout_ms=cfg.db.busy_timeout_ms)
    apply_migrations(conn)

    if args.replay is not None:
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

    buf = profile.build_live_buffer(cfg.sampler)
    sampler = Sampler(buffer=buf, decoder=decoder, conn=conn)
    period = 1.0 / cfg.sampler.tick_hz if cfg.sampler.tick_hz > 0 else 0.05
    start = time.monotonic()

    try:
        with buf:
            while True:
                tick_start = time.monotonic()
                sampler.tick()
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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
