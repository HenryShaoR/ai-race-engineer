"""``racing-gui``: serve the local web GUI."""

from __future__ import annotations

import argparse
import secrets
import webbrowser
from pathlib import Path

from aiohttp import web

from racing.common.config import AppConfig, load_app_config
from racing.common.logging import configure_logging
from racing.common.process import install_graceful_shutdown
from racing.gui.app import create_app
from racing.gui.settings import GuiSettings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the AI Race Engineer web GUI.")
    parser.add_argument("--host", default=None, help="Listen address (default: gui.host)")
    parser.add_argument("--port", type=int, default=None, help="Listen port (default: gui.port)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the GUI in a browser")
    parser.add_argument("--dev", action="store_true", help="Also accept the Vite dev server (npm run dev)")
    return parser


def _load_config() -> tuple[AppConfig, str | None]:
    """The config, or the defaults plus the error, so a broken config.yaml can still be fixed from the GUI."""
    try:
        return load_app_config(), None
    except (ValueError, OSError) as exc:
        return AppConfig(), str(exc)


def main(argv: list[str] | None = None) -> int:
    install_graceful_shutdown()
    args = _build_parser().parse_args(argv)
    cfg, config_error = _load_config()
    logger = configure_logging(cfg.log_level, process_name="gui")
    if config_error:
        logger.error("config.yaml did not load (running on defaults): %s", config_error)

    host = args.host or cfg.gui.host
    remote = host not in {"127.0.0.1", "localhost", "::1"}
    if remote and not cfg.gui.allow_remote:
        logger.error("Refusing to listen on %s: set gui.allow_remote: true in config.yaml first", host)
        return 2
    settings = GuiSettings.from_config(
        cfg, Path.cwd(), host=host, port=args.port, dev=args.dev,
        token=secrets.token_urlsafe(16) if remote else None, config_error=config_error,
    )
    url = f"http://{'127.0.0.1' if remote else host}:{settings.port}/"
    if settings.token:
        url += f"?token={settings.token}"
    logger.info("GUI at %s (database %s, replays %s)", url, settings.live_db, settings.replay_db)
    if cfg.gui.open_browser and not args.no_browser:
        webbrowser.open(url)
    web.run_app(create_app(settings), host=settings.host, port=settings.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
