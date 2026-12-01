"""racing-gui starts the sampler and the engineer with itself, unless told not to."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from racing.common.config import AppConfig
from racing.gui.app import create_app
from racing.gui.settings import GuiSettings
from racing.gui.supervisor import ManagedProcess


@pytest.fixture
def started(monkeypatch) -> list[tuple[str, list[str], dict[str, Any]]]:
    """Each start the GUI asks for, instead of spawning the real processes."""
    calls: list[tuple[str, list[str], dict[str, Any]]] = []

    async def fake_start(self: ManagedProcess, argv: list[str], **meta: Any) -> None:
        calls.append((self.name, argv, meta))

    monkeypatch.setattr(ManagedProcess, "start", fake_start)
    return calls


def _serve(settings: GuiSettings) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))):
            pass

    asyncio.run(main())


def test_starts_the_sampler_on_the_live_game_then_the_engineer(settings, started) -> None:
    _serve(replace(settings, autostart=True))
    assert [name for name, _, _ in started] == ["sampler", "agent"]
    (_, sampler_argv, sampler_meta), (_, agent_argv, agent_meta) = started
    assert "racing.sampler.main" in sampler_argv and "--replay" not in sampler_argv
    assert str(settings.live_db) in sampler_argv and str(settings.live_db) in agent_argv
    assert sampler_meta["mode"] == "live" and sampler_meta["db_profile"] == "live"
    assert "--fake" not in agent_argv and agent_meta == {"db_profile": "live", "fake": False}


def test_starts_nothing_unless_asked(settings, started) -> None:
    _serve(settings)
    assert started == []


def test_starts_nothing_when_the_config_does_not_load(settings, started) -> None:
    _serve(replace(settings, autostart=True, config_error="bad yaml"))
    assert started == []


def test_the_config_turns_it_on_and_the_command_line_off(tmp_path) -> None:
    cfg = AppConfig()
    assert cfg.gui.autostart is True
    assert GuiSettings.from_config(cfg, tmp_path).autostart is True
    assert GuiSettings.from_config(cfg, tmp_path, autostart=False).autostart is False
