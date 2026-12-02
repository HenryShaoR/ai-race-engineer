"""Resolved GUI settings: config.yaml's ``gui`` and ``db`` sections plus command-line overrides."""

from __future__ import annotations

import socket
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from racing.common.config import AppConfig

STATIC_DIR = Path(__file__).with_name("static")


class DbProfile(StrEnum):
    """Which database the GUI shows, and where the sampler it starts writes."""

    LIVE = "live"  # db.path: the race history, written by the sampler on the live game
    REPLAY = "replay"  # gui.replay_db_path: replays started from the GUI


def this_pc_names() -> tuple[str, ...]:
    """The names other devices may reach this PC by, besides its addresses (lower case)."""
    name = socket.gethostname().lower()
    return (name, f"{name}.local") if name else ()


@dataclass
class GuiSettings:
    workdir: Path
    live_db: Path
    replay_db: Path
    recordings_dir: Path
    busy_timeout_ms: int = 5000
    host: str = "127.0.0.1"
    port: int = 8765
    static_dir: Path = STATIC_DIR
    python_exe: str = sys.executable
    # Also accept the Vite dev server's origin (npm run dev on port 5173).
    dev: bool = False
    # Set when config.yaml failed to load; the GUI then runs on defaults and shows the error.
    config_error: str | None = None
    # Start the sampler and the engineer with the server (off unless the config or caller asks).
    autostart: bool = False
    extra_origins: tuple[str, ...] = field(default_factory=tuple)
    # Host-header names API calls may use besides an IP address and localhost (DNS-rebinding guard).
    host_names: tuple[str, ...] = field(default_factory=this_pc_names)

    @classmethod
    def from_config(cls, cfg: AppConfig, workdir: Path, **overrides: object) -> GuiSettings:
        def resolve(path: Path) -> Path:
            return path if path.is_absolute() else workdir / path

        settings = cls(
            workdir=workdir,
            live_db=resolve(cfg.db.path),
            replay_db=resolve(cfg.gui.replay_db_path),
            recordings_dir=resolve(cfg.gui.recordings_dir),
            busy_timeout_ms=cfg.db.busy_timeout_ms,
            host=cfg.gui.host,
            port=cfg.gui.port,
            autostart=cfg.gui.autostart,
        )
        for key, value in overrides.items():
            if value is not None:
                setattr(settings, key, value)
        return settings

    def db_path(self, profile: DbProfile) -> Path:
        return {DbProfile.LIVE: self.live_db, DbProfile.REPLAY: self.replay_db}[profile]
