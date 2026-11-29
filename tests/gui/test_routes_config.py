"""The config API: schema, masked values, validation, saving, and moving old keys."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from racing.common.config_file import read_raw
from racing.gui.app import create_app

API_KEY = "AQ.super-secret-key"


def _run(settings, scenario) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            await scenario(client)

    asyncio.run(main())


@pytest.fixture
def config_path(settings) -> Path:
    path = settings.workdir / "config.yaml"
    path.write_text(
        "# my settings\n"
        "sampler:\n"
        "  game_id: acc\n"
        "voice:\n"
        "  providers:\n"
        "    gemini:\n"
        f"      api_key: {API_KEY}\n",
        encoding="utf-8",
    )
    return path


def test_schema_has_help_and_the_games_index(settings, config_path) -> None:
    (settings.workdir / "config.example.yaml").write_text(
        "sampler:\n  # Which game to read\n  game_id: f1\n", encoding="utf-8")

    async def scenario(client: TestClient) -> None:
        schema = await (await client.get("/api/config/schema")).json()
        game_id = schema["fields"]["sampler"]["fields"]["game_id"]
        assert game_id["help"] == "Which game to read" and "acc" in game_id["choices"]
        assert schema["games_index"]["f1_25"] == "f1"

    _run(settings, scenario)


def test_secrets_never_leave_the_server(settings, config_path) -> None:
    async def scenario(client: TestClient) -> None:
        bodies = [await (await client.get(url)).text() for url in ("/api/config", "/api/config/schema")]
        assert all(API_KEY not in body for body in bodies)
        data = await (await client.get("/api/config")).json()
        assert data["values"]["voice"]["providers"]["gemini"]["api_key"] == {"__secret__": True, "set": True}
        assert data["effective"]["voice"]["providers"]["openai"]["api_key"] == {"__secret__": True, "set": False}
        assert data["effective"]["sampler"]["game_id"] == "acc" and data["load_error"] is None

    _run(settings, scenario)


def test_saving_keeps_the_secret_and_the_comments(settings, config_path) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.put("/api/config", json={"set": {
            "voice.strategy": "turn_based",
            "voice.providers.gemini.api_key": {"__secret__": True, "set": True},
        }})
        assert resp.status == 200, await resp.text()
        body = await resp.json()
        assert body["saved"] and body["restart_required"] == []

    _run(settings, scenario)
    raw = read_raw(config_path)
    assert raw["voice"]["strategy"] == "turn_based"
    assert raw["voice"]["providers"]["gemini"]["api_key"] == API_KEY
    assert config_path.read_text(encoding="utf-8").startswith("# my settings")


def test_invalid_edits_are_refused_with_the_field_path(settings, config_path) -> None:
    before = config_path.read_bytes()

    async def scenario(client: TestClient) -> None:
        for url, method in (("/api/config/validate", client.post), ("/api/config", client.put)):
            resp = await method(url, json={"set": {"sampler.games.f1.udp.port": 70000}})
            assert resp.status == 422
            (error,) = (await resp.json())["errors"]
            assert error["path"] == "sampler.games.f1.udp.port"
        ok = await client.post("/api/config/validate", json={"set": {"sampler.games.f1.udp.port": 20800}})
        assert (await ok.json()) == {"ok": True}
        assert (await client.put("/api/config", json={"set": []})).status == 400

    _run(settings, scenario)
    assert config_path.read_bytes() == before


def test_a_config_with_moved_keys_loads_with_an_error_and_can_be_fixed(settings, config_path) -> None:
    config_path.write_text("sampler:\n  udp_host: 0.0.0.0\n  udp_port: 20800\n", encoding="utf-8")

    async def scenario(client: TestClient) -> None:
        data = await (await client.get("/api/config")).json()
        assert "moved to sampler.games.f1.udp.port" in data["load_error"]
        assert data["values"]["sampler"]["udp_port"] == 20800
        resp = await client.put("/api/config", json={
            "set": {"sampler.games.f1.udp.host": "0.0.0.0", "sampler.games.f1.udp.port": 20800},
            "unset": ["sampler.udp_host", "sampler.udp_port"],
        })
        assert resp.status == 200, await resp.text()
        assert (await (await client.get("/api/config")).json())["load_error"] is None

    _run(settings, scenario)
    assert read_raw(config_path) == {"sampler": {"games": {"f1": {"udp": {"host": "0.0.0.0", "port": 20800}}}}}


def test_config_is_only_for_the_host_pc(settings, config_path) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await (await client.get("/api/status")).json())["client_local"] is True
        with mock.patch("racing.gui.app.is_local_request", return_value=False), \
             mock.patch("racing.gui.routes.status.is_local_request", return_value=False):
            for method, url in (("GET", "/api/config"), ("GET", "/api/config/schema"), ("PUT", "/api/config"),
                                ("POST", "/api/voice/bind")):
                assert (await client.request(method, url, json={})).status == 403, url
            assert (await client.get("/api/sessions")).status == 200  # everything else still works
            assert (await (await client.get("/api/status")).json())["client_local"] is False

    _run(settings, scenario)


def test_gui_settings_need_a_gui_restart(settings, config_path) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.put("/api/config", json={"set": {"gui.port": 8800}})).json()
        assert body["restart_required"] == ["gui"]

    _run(settings, scenario)
