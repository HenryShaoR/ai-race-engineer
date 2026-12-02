"""Sampler process CLI entrypoint supporting live UDP or replay fixtures."""

from __future__ import annotations

import argparse
import functools
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from racing.common.config import AppConfig, load_app_config
from racing.common.db import apply_migrations, connect_db
from racing.common.logging import configure_logging
from racing.common.process import install_graceful_shutdown
from racing.sampler.buffers.replay import RecordingReader, ReplayBuffer
from racing.sampler.detect import GameDetector
from racing.sampler.game_spec import GameSpec
from racing.sampler.registry import GameRegistry, default_registry
from racing.sampler.sampler import Sampler

logger = logging.getLogger("racing.sampler")
AUTO_GAME_ID = "auto"
PROCESS_CHECK_S = 1.0  # how often auto mode looks for a game, and whether it still runs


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
    parser.add_argument(
        "--new-sessions",
        action="store_true",
        help="Always start new sessions, never continue a stored one with the same uid (importing a recording)",
    )
    parser.add_argument(
        "--recorded-time",
        action="store_true",
        help="Shift replay timestamps to when the recording was made (importing a recording into the history)",
    )
    return parser


def _run_replay(sampler: Sampler, period_s: float) -> int | None:
    """Run the replay to the end; None when it was interrupted (Ctrl+C or Ctrl+Break)."""
    try:
        return sampler.run_replay(period_s=period_s)
    except KeyboardInterrupt:
        return None


@dataclass(frozen=True)
class _Run:
    """What one sampler run was asked to do."""

    args: argparse.Namespace
    cfg: AppConfig
    registry: GameRegistry
    db_path: Path
    period_s: float


def main(argv: list[str] | None = None) -> int:
    install_graceful_shutdown()
    start_s = time.monotonic()
    args = _build_parser().parse_args(argv)
    cfg = load_app_config()
    configure_logging(cfg.log_level, process_name="sampler")
    run = _Run(
        args=args,
        cfg=cfg,
        registry=default_registry(),
        db_path=args.db if args.db is not None else cfg.db.path,
        period_s=1.0 / cfg.sampler.tick_hz if cfg.sampler.tick_hz > 0 else 0.05,
    )
    game_id, composite = _resolve_game(run)
    conn = connect_db(run.db_path, busy_timeout_ms=cfg.db.busy_timeout_ms)
    apply_migrations(conn)
    if args.replay is not None:
        return _main_replay(run, conn, game_id, composite)
    return _main_live(run, conn, game_id, start_s)


def _resolve_game(run: _Run) -> tuple[str, bool]:
    """The game to decode, and whether a replay was recorded from a composite transport.

    A replay uses the game it was recorded with; an unknown game fails before the database is touched.
    """
    game_id = run.cfg.sampler.game_id
    composite = False
    if run.args.replay is not None:
        header = RecordingReader(run.args.replay).read_header()
        composite = header.transport == "composite"
        if header.game_id != game_id and header.game_id in run.registry.list_games():
            logger.info(
                "Replay was recorded with game_id=%s; using it instead of config game_id=%s",
                header.game_id,
                game_id,
            )
            game_id = header.game_id
    if game_id != AUTO_GAME_ID or run.args.replay is not None:
        run.registry.get(game_id)
    return game_id, composite


def _main_replay(run: _Run, conn: sqlite3.Connection, game_id: str, composite: bool) -> int:
    args = run.args
    wall_clock = not args.recorded_time and (args.wall_clock if args.wall_clock is not None else args.speed > 0)
    logger.info(
        "Starting sampler replay (game_id=%s, db=%s, replay=%s, speed=%.2f, wall_clock=%s, log_level=%s)",
        game_id,
        run.db_path,
        args.replay,
        args.speed,
        wall_clock,
        run.cfg.log_level,
    )
    buf = ReplayBuffer(args.replay, speed=args.speed, wall_clock=wall_clock, recorded_time=args.recorded_time)
    sampler = Sampler(
        buffer=buf,
        decoder=run.registry.get(game_id).decoder(composite=composite),
        conn=conn,
        clock=lambda: buf.last_timestamp_s,
        resume_sessions=not args.new_sessions,
    )
    try:
        ticks = _run_replay(sampler, run.period_s)
        if ticks is None:
            logger.info("Sampler replay interrupted; shutting down cleanly.")
        else:
            logger.info("Replayed %d ticks into %s (session_id=%s)", ticks, run.db_path, sampler.session_id)
    finally:
        sampler.close()
        conn.close()
    return 0


def _main_live(run: _Run, conn: sqlite3.Connection, game_id: str, start_s: float) -> int:
    deadline = start_s + run.args.duration if run.args.duration > 0 else None
    try:
        if game_id == AUTO_GAME_ID:
            run_auto(run.registry, run.cfg, conn, run.db_path, run.period_s, deadline)
        else:
            spec = run.registry.get(game_id)
            _log_live_start(spec, run.cfg, run.db_path, run.args.duration)
            run_live(spec, run.cfg, conn, run.period_s, deadline)
    except KeyboardInterrupt:
        logger.info("Sampler interrupted; shutting down cleanly.")
    finally:
        conn.close()
    return 0


def _log_live_start(spec: GameSpec, cfg: AppConfig, db_path: Path, duration_s: float) -> None:
    logger.info(
        "Starting live sampler (game_id=%s, %s, tick_hz=%.1f, db=%s, duration=%s, log_level=%s)",
        spec.game_id,
        spec.describe_live(cfg.sampler),
        cfg.sampler.tick_hz,
        db_path,
        f"{duration_s:.1f}s" if duration_s > 0 else "unlimited",
        cfg.log_level,
    )


def run_live(
    spec: GameSpec,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    period: float,
    deadline: float | None,
    still_running: Callable[[], bool] = lambda: True,
) -> None:
    """Sample one game until the deadline, Ctrl+C, or ``still_running()`` turns False (checked each second)."""
    decoder = spec.decoder(composite=spec.composite_enabled(cfg.sampler))
    buf = spec.build_live_buffer(cfg.sampler)
    sampler = Sampler(buffer=buf, decoder=decoder, conn=conn)
    ticks = 0
    next_check = time.monotonic() + PROCESS_CHECK_S
    try:
        with buf:
            while True:
                tick_start = time.monotonic()
                sampler.tick()
                ticks += 1
                if deadline is not None and tick_start >= deadline:
                    break
                if tick_start >= next_check:
                    next_check = tick_start + PROCESS_CHECK_S
                    if not still_running():
                        break
                sleep_time = period - (time.monotonic() - tick_start)
                if sleep_time > 0:
                    time.sleep(sleep_time)
    finally:
        sampler.close()
        logger.info("Sampler finished (%d ticks, session_id=%s)", ticks, sampler.session_id)


def run_auto(
    registry: GameRegistry,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    db_path: Path,
    period: float,
    deadline: float | None,
    *,
    sample: Callable[..., None] = run_live,
) -> None:
    """``game_id: auto``: sample whichever game runs; detect again only once it has exited.

    ``sample`` runs one game's live sampler (``run_live``) until it exits.
    """
    detector = GameDetector(registry.specs())
    logger.info("Waiting for a supported game to start (game_id=auto)...")
    while deadline is None or time.monotonic() < deadline:
        found = detector.detect()
        if found is None:
            time.sleep(PROCESS_CHECK_S)
            continue
        pid, spec = found
        logger.info("Detected %s (pid %d)", spec.game_id, pid)
        _log_live_start(spec, cfg, db_path, 0.0)
        sample(spec, cfg, conn, period, deadline, functools.partial(detector.running, pid, spec))
        logger.info("%s has exited; waiting for a supported game to start...", spec.game_id)

if __name__ == "__main__":
    raise SystemExit(main())
