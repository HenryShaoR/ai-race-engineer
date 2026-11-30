"""Voice setup routes, with the racing-ptt subprocess replaced by canned results."""

from __future__ import annotations

import asyncio
import sys
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from racing.gui import tools
from racing.gui.app import create_app
from racing.gui.context import GUI
from racing.gui.supervisor import ProcState


def _run(settings, scenario) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            await scenario(client)

    asyncio.run(main())


def test_devices_and_bind_run_racing_ptt(settings) -> None:
    calls: list[list[str]] = []

    async def fake_run_json(argv, *, cwd, timeout_s):
        calls.append(argv)
        if "devices" in argv:
            return {"wheels": [{"guid": "g-1", "name": "Wheel"}], "audio_inputs": [], "audio_outputs": []}
        return {"kind": "wheel", "wheel_device": "g-1", "wheel_device_name": "Wheel", "wheel_button": 22}

    async def scenario(client: TestClient) -> None:
        assert (await (await client.get("/api/voice/devices")).json())["wheels"][0]["name"] == "Wheel"
        result = await (await client.post("/api/voice/bind", json={"target": "wheel"})).json()
        assert result["wheel_button"] == 22
        assert (await client.post("/api/voice/bind", json={"target": "mouse"})).status == 400

    with mock.patch("racing.gui.routes.voice.run_json", fake_run_json):
        _run(settings, scenario)
    assert calls[1][-6:] == ["bind", "--target", "wheel", "--timeout", "15", "--json"]


def test_binding_waits_until_the_engineer_is_stopped(settings) -> None:
    async def scenario(client: TestClient) -> None:
        agent = client.server.app[GUI].supervisor.get("agent")
        agent.state = ProcState.RUNNING
        resp = await client.post("/api/voice/bind", json={"target": "keyboard"})
        assert resp.status == 409 and "Stop the engineer" in (await resp.json())["error"]
        agent.state = ProcState.STOPPED

    _run(settings, scenario)


def test_a_failed_press_is_reported(settings) -> None:
    async def fail(argv, *, cwd, timeout_s):
        raise tools.ToolError("No key pressed within 15 seconds")

    async def scenario(client: TestClient) -> None:
        resp = await client.post("/api/voice/bind", json={"target": "keyboard"})
        assert resp.status == 422 and "No key pressed" in (await resp.json())["error"]

    with mock.patch("racing.gui.routes.voice.run_json", fail):
        _run(settings, scenario)


def test_run_json_reports_errors_and_timeouts(tmp_path) -> None:
    async def scenario() -> None:
        ok = await tools.run_json([sys.executable, "-c", "print('{\"a\": 1}')"], cwd=tmp_path, timeout_s=10)
        assert ok == {"a": 1}
        with pytest.raises(tools.ToolError, match="no wheel found"):
            await tools.run_json([sys.executable, "-c", "import sys; print('Error: no wheel found', file=sys.stderr); sys.exit(1)"],
                                 cwd=tmp_path, timeout_s=10)
        with pytest.raises(tools.ToolError, match="timed out"):
            await tools.run_json([sys.executable, "-c", "import time; time.sleep(10)"], cwd=tmp_path, timeout_s=0.5)

    asyncio.run(scenario())


def test_callouts_are_listed_and_played_through_racing_ptt(settings) -> None:
    calls: list[list[str]] = []

    async def fake_run_json(argv, *, cwd, timeout_s):
        calls.append(argv)
        if "callouts" in argv:
            return {"items": [{"event_type": "yellow_flag", "phrase": "Yellow flag.", "recorded": True}]}
        return {"event_type": argv[-2], "duration_ms": 1200, "recorded": True}

    async def scenario(client: TestClient) -> None:
        items = (await (await client.get("/api/voice/callouts")).json())["items"]
        assert items[0]["event_type"] == "yellow_flag"
        played = await (await client.post("/api/voice/play-callout", json={"event_type": "yellow_flag"})).json()
        assert played["duration_ms"] == 1200
        assert (await client.post("/api/voice/play-callout", json={"event_type": "x; rm"})).status == 400
        client.server.app[GUI].supervisor.get("agent").state = ProcState.RUNNING
        assert (await client.post("/api/voice/play-callout", json={"event_type": "yellow_flag"})).status == 409
        client.server.app[GUI].supervisor.get("agent").state = ProcState.STOPPED

    with mock.patch("racing.gui.routes.voice.run_json", fake_run_json):
        _run(settings, scenario)
    assert calls[1][-3:] == ["play-callout", "yellow_flag", "--json"]
