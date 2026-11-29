"""The GUI's HTTP API and WebSocket, served by aiohttp's test server."""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import replace
from typing import AsyncIterator, Awaitable, Callable

from aiohttp.test_utils import TestClient, TestServer

from racing.gui.app import create_app
from racing.gui.settings import GuiSettings


@contextlib.asynccontextmanager
async def _client(settings: GuiSettings) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app(settings))) as client:
        yield client


def _run(settings: GuiSettings, scenario: Callable[[TestClient], Awaitable[None]]) -> None:
    async def main() -> None:
        async with _client(settings) as client:
            await scenario(client)

    asyncio.run(main())


def test_status_reports_the_database_and_processes(settings) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.get("/api/status")
        assert resp.status == 200
        body = await resp.json()
        assert body["db_profile"] == "live"
        assert body["heartbeat"]["status"] == "stopped"
        assert body["active_session"]["track"]
        assert [p["name"] for p in body["processes"]] == ["sampler", "agent"]
        assert {p["state"] for p in body["processes"]} == {"stopped"}

    _run(settings, scenario)


def test_sessions_are_listed_with_paging(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.get("/api/sessions?limit=10")).json()
        assert body["total"] == 1 and len(body["items"]) == 1
        assert body["items"][0]["lap_count"] >= 3
        assert (await client.get("/api/sessions?limit=abc")).status == 400

    _run(settings, scenario)


def test_recordings_are_listed_and_paths_outside_the_folder_refused(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.get("/api/recordings")).json()
        assert [item["path"] for item in body["items"]] == ["synthetic_f1.rec"]
        for bad in ("../race.db", "..\\race.db", "missing.rec"):
            resp = await client.post("/api/processes/sampler/start", json={"mode": "replay", "replay_path": bad})
            assert resp.status == 400, bad
        assert (await client.post("/api/processes/nope/stop")).status == 404

    _run(settings, scenario)


def test_switching_databases(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.post("/api/db/profile", json={"profile": "replay"})).json()
        assert body["db_profile"] == "replay" and body["active_session"] is None
        assert (await client.post("/api/db/profile", json={"profile": "other"})).status == 400

    _run(settings, scenario)


def test_snapshot_and_websocket_hello(settings) -> None:
    async def scenario(client: TestClient) -> None:
        snap = await (await client.get("/api/live/snapshot")).json()
        assert snap["session"]["id"] and "own_car" in snap["domains"] and snap["events"]
        ws = await client.ws_connect("/ws")
        await ws.send_str(json.dumps({"t": "sub", "topics": ["state", "events", "bogus"]}))
        hello = json.loads((await ws.receive(timeout=5)).data)
        assert hello["t"] == "hello" and hello["session"]["id"] == snap["session"]["id"]
        assert len(hello["processes"]) == 2
        await ws.close()

    _run(settings, scenario)


def test_cross_origin_requests_are_refused(settings) -> None:
    async def scenario(client: TestClient) -> None:
        evil = {"Origin": "http://evil.example"}
        assert (await client.post("/api/processes/agent/stop", headers=evil)).status == 403
        assert (await client.get("/api/status", headers=evil)).status == 403
        same = {"Origin": f"http://{client.server.host}:{client.server.port}"}
        assert (await client.get("/api/status", headers=same)).status == 200

    _run(settings, scenario)


def test_the_token_is_required_when_set(settings) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await client.get("/api/status")).status == 401
        assert (await client.get("/api/status", headers={"X-Gui-Token": "wrong"})).status == 401
        assert (await client.get("/api/status", headers={"X-Gui-Token": "s3cret"})).status == 200
        assert (await client.get("/api/status?token=s3cret")).status == 200
        page = await client.get("/")  # the page itself loads; it then calls the API with the token
        assert page.status == 200

    _run(replace(settings, token="s3cret"), scenario)


def test_the_page_explains_how_to_build_the_frontend(settings) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.get("/sessions/3")
        assert resp.status == 200 and "not built yet" in await resp.text()
        assert (await client.get("/api/nothing-here")).status == 404

    _run(settings, scenario)


def test_the_built_frontend_is_served_with_client_side_routes(settings, tmp_path) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<div id=root></div>", encoding="utf-8")
    (static / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")

    async def scenario(client: TestClient) -> None:
        assert await (await client.get("/sessions/3")).text() == "<div id=root></div>"
        assert await (await client.get("/assets/app.js")).text() == "console.log(1)"

    _run(replace(settings, static_dir=static), scenario)


def test_a_replay_started_from_the_gui_writes_the_replay_database(settings) -> None:
    """End to end: the real sampler process, started and watched through the API."""

    async def scenario(client: TestClient) -> None:
        resp = await client.post("/api/processes/sampler/start",
                                 json={"mode": "replay", "replay_path": "synthetic_f1.rec", "speed": 0})
        assert resp.status == 200, await resp.text()
        info = await resp.json()
        assert info["state"] == "running" and info["db_profile"] == "replay"
        assert "--wall-clock" in info["argv"]
        for _ in range(300):
            info = (await (await client.get("/api/status")).json())["processes"][0]
            if info["state"] != "running":
                break
            await asyncio.sleep(0.1)
        logs = await (await client.get("/api/processes/sampler/logs?tail=50")).json()
        assert info["state"] == "exited", logs
        assert any("Replayed" in line["text"] for line in logs["lines"])
        status = await (await client.get("/api/status")).json()
        assert status["db_profile"] == "replay"
        assert status["heartbeat"]["status"] == "stopped"
        sessions = await (await client.get("/api/sessions")).json()
        assert sessions["total"] == 1 and sessions["items"][0]["event_count"] > 0

    _run(settings, scenario)
