"""Session detail routes: laps, samples, radio, timeline and delete."""

from __future__ import annotations

import time

from aiohttp.test_utils import TestClient

from racing.common.db import connect_db
from tests.support.gui import run_gui


def test_session_detail_routes(settings) -> None:
    async def scenario(client: TestClient) -> None:
        sid = (await (await client.get("/api/sessions")).json())["items"][0]["id"]
        detail = await (await client.get(f"/api/sessions/{sid}")).json()
        assert detail["id"] == sid and "capabilities" in detail
        laps = (await (await client.get(f"/api/sessions/{sid}/laps")).json())["items"]
        assert len(laps) >= 3
        samples = await (await client.get(f"/api/sessions/{sid}/samples?fields=own_car.speed_kph&max_points=4")).json()
        assert len(samples["fields"]["own_car.speed_kph"]) == len(samples["recorded_at"]) <= 5
        assert (await client.get(f"/api/sessions/{sid}/samples?fields=nope")).status == 400
        assert (await client.get(f"/api/sessions/{sid}/samples")).status == 400
        timeline = (await (await client.get(f"/api/sessions/{sid}/timeline")).json())["items"]
        assert timeline and timeline[0]["kind"] == "event"
        traces = await (await client.get(f"/api/sessions/{sid}/traces")).json()
        assert traces["total"] > 0 and "throttle_pct" in traces["fields"]
        assert (await (await client.get(f"/api/sessions/{sid}/conversation")).json())["items"] == []
        assert (await client.get("/api/sessions/999")).status == 404
        assert (await client.get("/api/sessions/999/laps")).status == 404
        assert (await client.get("/api/sessions/abc")).status == 400

    run_gui(settings, scenario)


def test_delete_refuses_a_session_still_being_recorded(settings) -> None:
    conn = connect_db(settings.live_db)
    sid = conn.execute("SELECT MAX(id) FROM sessions").fetchone()[0]
    conn.execute("UPDATE sessions SET ended_at = NULL WHERE id = ?", (sid,))
    conn.execute("UPDATE heartbeat SET status = 'running', updated_at = ?", (time.time(),))
    conn.commit()
    conn.close()

    async def scenario(client: TestClient) -> None:
        assert (await client.delete(f"/api/sessions/{sid}")).status == 409
        conn = connect_db(settings.live_db)
        conn.execute("UPDATE heartbeat SET status = 'stopped'")
        conn.commit()
        conn.close()
        assert (await client.delete(f"/api/sessions/{sid}")).status == 200
        assert (await client.get(f"/api/sessions/{sid}")).status == 404
        assert (await client.delete(f"/api/sessions/{sid}")).status == 404

    run_gui(settings, scenario)


def test_live_pit_estimate(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.get("/api/live/pit-estimate?stationary_s=5")).json()
        assert body["available"], body
        data = body["data"]
        assert data["estimated_position"] >= 1 and data["breakdown"]["stationary_source"] == "given"
        assert data["breakdown"]["stationary_s"] == 5.0
        assert (await client.get("/api/live/pit-estimate?stationary_s=abc")).status == 400
        assert (await client.get("/api/live/pit-estimate?stationary_s=-1")).status == 400

    run_gui(settings, scenario)


def test_playback_frames_come_in_time_windows(settings) -> None:
    async def scenario(client: TestClient) -> None:
        sid = (await (await client.get("/api/sessions")).json())["items"][0]["id"]
        whole = await (await client.get(f"/api/sessions/{sid}/frames")).json()
        assert whole["count"] == len(whole["frames"]) > 3
        assert whole["first"] == whole["frames"][0]["t"] and whole["last"] == whole["frames"][-1]["t"]
        assert {"own_car", "standings", "session"} <= set(whole["frames"][-1]["domains"])  # enough to draw every card
        times = [f["t"] for f in whole["frames"]]
        mid = times[len(times) // 2]
        part = await (await client.get(f"/api/sessions/{sid}/frames", params={"from": mid, "to": times[-1], "limit": 2})).json()
        assert [f["t"] for f in part["frames"]] == [t for t in times if mid <= t < times[-1]][:2]
        assert (await client.get(f"/api/sessions/{sid}/frames?from=x")).status == 400

    run_gui(settings, scenario)


def test_a_finished_session_has_the_engineers_summary(settings) -> None:
    async def scenario(client: TestClient) -> None:
        sid = (await (await client.get("/api/sessions")).json())["items"][0]["id"]
        summary = await (await client.get(f"/api/sessions/{sid}/summary")).json()
        assert summary["available"], summary
        data = summary["data"]
        assert data["session"]["session_id"] == sid and data["session"]["track"] == "Monza"
        assert data["position_and_gaps"]["position"] is not None
        assert (await client.get("/api/sessions/999/summary")).status == 404

    run_gui(settings, scenario)
