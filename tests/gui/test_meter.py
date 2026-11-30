"""The GUI's mic meter: started by the first request, stopped once nobody asks, errors reported."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from racing.gui.app import create_app
from racing.gui.context import GUI
from racing.gui.meter import MicMeter
from racing.gui.supervisor import ProcState

_PRINTS = "import json, time\nwhile True:\n    print(json.dumps({'level_dbfs': -40.0}), flush=True)\n    time.sleep(0.05)\n"
_FAILS = "import sys\nprint('Error: Audio input device matching \"USB\" not found', file=sys.stderr)\nsys.exit(1)\n"


async def _until(predicate, timeout_s: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.05)


def test_readings_arrive_and_the_meter_stops_when_nobody_asks(tmp_path: Path) -> None:
    async def main() -> None:
        meter = MicMeter([sys.executable, "-c", _PRINTS], cwd=tmp_path, idle_stop_s=0.5)
        assert (await meter.read())["reading"] is None  # just started
        await _until(lambda: meter.reading is not None)
        assert (await meter.read())["reading"] == {"level_dbfs": -40.0}
        await _until(lambda: not meter.running)  # no request for 0.5 s: the mic is released
        await meter.stop()

    asyncio.run(main())


def test_a_meter_that_cannot_open_the_mic_says_why(tmp_path: Path) -> None:
    async def main() -> None:
        meter = MicMeter([sys.executable, "-c", _FAILS], cwd=tmp_path, retry_after_s=0.5)
        await meter.read()
        await _until(lambda: not meter.running)
        result = await meter.read()  # not retried at once: polling must not spawn a process each time
        assert "not found" in result["error"] and not meter.running
        await asyncio.sleep(0.6)
        assert (await meter.read())["error"] is None and meter.running  # retried after a pause
        await meter.stop()

    asyncio.run(main())


def test_the_route_leaves_the_mic_to_a_running_engineer(settings) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            gui = client.server.app[GUI]
            gui.meter.argv = [sys.executable, "-c", _PRINTS]
            assert (await client.get("/api/voice/meter")).status == 200
            gui.supervisor.get("agent").state = ProcState.RUNNING
            assert (await client.get("/api/voice/meter")).status == 409
            gui.supervisor.get("agent").state = ProcState.STOPPED
            await gui.meter.stop()

    asyncio.run(main())
