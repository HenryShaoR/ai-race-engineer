"""``racing-gui``: serve the local web GUI."""

from __future__ import annotations

import argparse
import socket
import webbrowser
from collections.abc import Callable
from pathlib import Path

from aiohttp import web

from racing.common.config import AppConfig, load_app_config
from racing.common.logging import configure_logging
from racing.common.process import end_children_with_this_process, install_graceful_shutdown
from racing.gui.app import create_app
from racing.gui.settings import GuiSettings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the AI Race Engineer web GUI.")
    parser.add_argument("--host", default=None, help="Listen address (default: gui.host)")
    parser.add_argument("--port", type=int, default=None, help="Listen port (default: gui.port)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the GUI in a browser")
    parser.add_argument("--dev", action="store_true", help="Also accept the Vite dev server (npm run dev)")
    parser.add_argument("--no-autostart", action="store_true",
                        help="Do not start the sampler and engineer with the GUI (default: gui.autostart)")
    return parser


def _load_config() -> tuple[AppConfig, str | None]:
    """The config, or the defaults plus the error, so a broken config.yaml can still be fixed from the GUI."""
    try:
        return load_app_config(), None
    except (ValueError, OSError) as exc:
        return AppConfig(), str(exc)


def _lan_addresses() -> list[str]:
    """This PC's IPv4 addresses other devices can reach it on (best effort)."""
    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        return []
    return [addr for addr in dict.fromkeys(addresses) if not addr.startswith("127.")]


def listen_urls(host: str, port: int, *, lan_addresses: Callable[[], list[str]] = _lan_addresses) -> list[str]:
    """The URLs to open the GUI with: localhost first, then each LAN address when listening on all of them."""
    hosts = ["127.0.0.1", *lan_addresses()] if host in {"0.0.0.0", "::"} else [host]
    return [f"http://{h}:{port}/" for h in hosts]


def main(argv: list[str] | None = None) -> int:
    install_graceful_shutdown()
    end_children_with_this_process()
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
        cfg, Path.cwd(), host=host, port=args.port, dev=args.dev, config_error=config_error,
        autostart=False if args.no_autostart else None,
    )
    urls = listen_urls(settings.host, settings.port)
    logger.info("GUI listening on %s:%d (database %s, replays %s)", settings.host, settings.port,
                settings.live_db, settings.replay_db)
    for url in urls:
        logger.info("Open the GUI at %s", url)
    if cfg.gui.open_browser and not args.no_browser:
        webbrowser.open(urls[0])
    web.run_app(create_app(settings), host=settings.host, port=settings.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
