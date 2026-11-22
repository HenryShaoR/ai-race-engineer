"""Configuration loading for sampler and app processes."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any


@dataclass
class DatabaseConfig:
    """SQLite database configuration."""

    path: Path = Path("data/race_engineer.db")
    busy_timeout_ms: int = 5000


@dataclass
class SamplerConfig:
    """Sampler loop and transport configuration."""

    game_id: str = "auto"
    tick_hz: float = 20.0
    udp_host: str = "127.0.0.1"
    udp_port: int = 20777


@dataclass
class AppConfig:
    """Top-level configuration shared by sampler and app."""

    db: DatabaseConfig = field(default_factory=DatabaseConfig)
    sampler: SamplerConfig = field(default_factory=SamplerConfig)
    log_level: str = "INFO"


def _parse_config_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    raw_bytes = path.read_bytes()
    if suffix == ".toml":
        return tomllib.loads(raw_bytes.decode("utf-8"))
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise RuntimeError("PyYAML is required to load YAML configuration files") from exc
        loaded = yaml.safe_load(raw_bytes.decode("utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    raise ValueError(f"Unsupported config format: {path.suffix}")


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load configuration from an optional TOML/YAML file and environment overrides."""
    data: dict[str, Any] = {}
    if path is not None:
        cfg_path = Path(path)
        if not cfg_path.exists():
            raise FileNotFoundError(cfg_path)
        data = _parse_config_file(cfg_path)

    db_data = data.get("db", {})
    sampler_data = data.get("sampler", {})

    db_path = Path(os.environ.get("RACING_DB_PATH") or db_data.get("path", "data/race_engineer.db"))
    busy_timeout = int(
        os.environ.get("RACING_BUSY_TIMEOUT_MS") or db_data.get("busy_timeout_ms", 5000)
    )
    game_id = str(os.environ.get("RACING_GAME_ID") or sampler_data.get("game_id", "auto"))
    tick_hz = float(os.environ.get("RACING_TICK_HZ") or sampler_data.get("tick_hz", 20.0))
    udp_host = str(os.environ.get("RACING_UDP_HOST") or sampler_data.get("udp_host", "127.0.0.1"))
    udp_port = int(os.environ.get("RACING_UDP_PORT") or sampler_data.get("udp_port", 20777))
    log_level = str(os.environ.get("RACING_LOG_LEVEL") or data.get("log_level", "INFO")).upper()

    return AppConfig(
        db=DatabaseConfig(path=db_path, busy_timeout_ms=busy_timeout),
        sampler=SamplerConfig(
            game_id=game_id,
            tick_hz=tick_hz,
            udp_host=udp_host,
            udp_port=udp_port,
        ),
        log_level=log_level,
    )
