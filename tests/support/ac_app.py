"""Test helpers moved from test_phase4_ac_app.py."""

from __future__ import annotations

import importlib.util
import types
from pathlib import Path

from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.decoders.maps.ac import AC_SPEC
from racing.sampler.decoders.maps.ac_structs import (
    AcAppBlock,
    AcGraphics,
)
from tests.support.ac import ac_graphics, ac_physics, ac_static
from tests.support.decode import DecodeDriver
from tests.support.paths import REPO_ROOT

APP_DIR = REPO_ROOT / "integrations" / "assettocorsa" / "apps" / "python" / "AiRaceEngineer"


RACE = 2  # AC graphics.session


def _load(path: Path, name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def app_block(cars: list[dict], *, sequence: int = 2, focused: int = 0, version: int = 1) -> bytes:
    """cars: dicts with carId, name, laps, spline, rt (realtime pos), lb (leaderboard pos), ..."""
    b = AcAppBlock()
    b.version, b.sequence, b.numCars, b.focusedCar = version, sequence, len(cars), focused
    for i, c in enumerate(cars):
        car = b.cars[i]
        car.carId = c.get("carId", i)
        car.driverName = c.get("name", f"Driver {i}").encode("utf-8")
        car.carModel = b"ks_car"
        car.lapCount = c.get("laps", 0)
        car.lastLapMs = c.get("last", 0)
        car.bestLapMs = c.get("best", 0)
        car.lapInvalid = 1 if c.get("invalid") else 0
        car.inPitline = 1 if c.get("pit") else 0
        car.connected = 0 if c.get("disconnected") else 1
        car.leaderboardPos = c.get("lb", i)
        car.realtimePos = c.get("rt", i)
        car.spline = c.get("spline", 0.0)
    return bytes(b)


def race_graphics(i: int, *, laps: int = 1, cur_ms: int = 30000, flag: int = 0, total: int = 5, **kw) -> bytes:
    g = AcGraphics.from_buffer_copy(
        ac_graphics(packet_id=i, session=RACE, completed_laps=laps, cur_ms=cur_ms, flag=flag, **kw)
    )
    g.numberOfLaps = total
    return bytes(g)


def _write_app_race(path: Path) -> None:
    """5-lap race, 60 s laps: car 1 leads by 1.5 s, player (car 0) is 2nd, car 2 4 s behind.
    The player's lap 2 is invalid. Positions from the 0-based real-time board."""
    with RecordingWriter(path, game_id="ac", transport="composite") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", ac_static(), 0.0)
        cars = ((0, 0.0, "Me"), (1, -1.5, "Leader"), (2, 4.0, "Back"))
        for i in range(1, 1250):
            ts = i * 0.25
            rows = []
            for idx, delay, name in cars:
                p = max(0.0, (ts - delay) / 60.0)
                laps = int(p)
                rows.append(dict(carId=idx, name=name, laps=laps, spline=p - laps,
                                 last=60000 if laps else 0, best=60000 if laps else 0,
                                 invalid=idx == 0 and laps == 1 and p - laps > 0.5))
            for rank, row in enumerate(sorted(rows, key=lambda r: -(r["laps"] + r["spline"]))):
                row["rt"] = row["lb"] = rank
            put("cars", app_block(sorted(rows, key=lambda r: r["carId"]), sequence=2 * i), ts)
            if i % 2 == 0:
                p = ts / 60.0
                put("physics", ac_physics(packet_id=1000 + i, fuel_l=40.0 - ts * 0.01), ts)
                put("graphics", race_graphics(i, laps=int(p), cur_ms=int((p - int(p)) * 60000),
                                              last_ms=60000 if int(p) else 0, distance=ts * 60.0,
                                              norm_pos=p - int(p), position=2), ts)


def decode_ac_app(app: bool = True) -> DecodeDriver:
    return DecodeDriver(AC_SPEC.with_app(app).build_decoder())
