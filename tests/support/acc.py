"""Test helpers moved from test_phase4_acc.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.games.ac.acc import ACC_SPEC
from racing.sampler.games.ac.structs import AccGraphics, AccPhysics, AccStatic
from tests.support.decode import DecodeDriver
from tests.support.structs import fill_struct, set_wstr


def acc_static() -> bytes:
    st = AccStatic()
    set_wstr(st.smVersion, "1.9")
    set_wstr(st.acVersion, "1.7")
    set_wstr(st.track, "brands_hatch")
    set_wstr(st.carModel, "mclaren_720s_gt3_evo")
    set_wstr(st.trackConfiguration, "track config")
    st.numCars = 20
    st.maxRpm = 7700
    st.maxFuel = 120.0
    st.trackSPlineLength = 0.0  # ACC leaves this at 0
    set_wstr(st.dryTyresName, "DHE")
    set_wstr(st.wetTyresName, "WH")
    return bytes(st)


def acc_graphics(
    *,
    packet_id: int,
    status: int = 2,
    session: int = 2,
    session_index: int = 0,
    completed_laps: int = 0,
    position: int = 20,
    cur_ms: int = 11732,
    last_ms: int = 2147483647,
    best_ms: int = 2147483647,
    sector: int = 0,
    last_sector_ms: int = 0,
    distance: float = 310.0,
    in_pit_lane: int = 0,
    flag: int = 0,
    global_flags: dict[str, int] | None = None,
    rain: int = 0,
    grip: int = 2,
    tc: int = 6,
    abs_: int = 6,
    engine_map: int = 0,
    session_time_left: float = 300000.0,
) -> bytes:
    g = AccGraphics()
    g.packetId = packet_id
    g.status = status
    g.session = session
    g.sessionIndex = session_index
    g.completedLaps = completed_laps
    g.position = position
    g.iCurrentTime = cur_ms
    g.iLastTime = last_ms
    g.iBestTime = best_ms
    g.currentSectorIndex = sector
    g.lastSectorTime = last_sector_ms
    g.distanceTraveled = distance
    g.isInPitLane = in_pit_lane
    g.flag = flag
    g.isValidLap = 1  # stuck at 1 in ACC
    g.mandatoryPitDone = 1
    g.rainIntensity = rain
    g.trackGripStatus = grip
    g.TC = tc
    g.ABS = abs_
    g.EngineMap = engine_map
    g.sessionTimeLeft = session_time_left
    g.activeCars = 20
    for name, value in (global_flags or {"GlobalGreen": 1}).items():
        setattr(g, name, value)
    set_wstr(g.tyreCompound, "dry_compound")
    set_wstr(g.trackStatus, "OPTIMUM")
    return bytes(g)


def acc_physics(
    *, packet_id: int, fuel_l: float = 61.78, ready: bool = True, limiter: int = 0, **fields: Any
) -> bytes:
    p = AccPhysics()
    p.packetId = packet_id
    if not ready:
        return bytes(p)  # ACC's all-zero block before the car is loaded
    p.fuel = fuel_l
    p.gear = 2
    p.rpms = 4641
    p.speedKmh = 90.4
    p.pitLimiterOn = limiter
    p.brakeBias = 0.75  # per-car offset in ACC; not mapped
    p.airTemp = 30.1
    p.roadTemp = 37.3
    p.waterTemp = 78.0
    for i in range(4):
        p.wheelsPressure[i] = 24.6
        p.tyreCoreTemperature[i] = 70.0
        p.tyreTemp[i] = 70.0
        p.brakeTemp[i] = 157.0
        p.padLife[i] = 29.0
    fill_struct(p, fields)  # e.g. suspensionDamage=[...]
    return bytes(p)


def _write_acc_race(path: Path) -> None:
    """Start under red, green at 43.5 s, pit lane on lap 1, yellow in sector 2, white, chequered."""
    with RecordingWriter(path, game_id="acc", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", acc_static(), 0.0)
        put("physics", acc_physics(packet_id=126, ready=False), 0.0)
        laps = [(0.0, 193.87, 145592), (193.87, 320.32, 126442), (320.32, 412.53, 92202)]
        fuel = 62.0
        for i in range(1, 830):
            ts = i * 0.5
            lap_idx = next((n for n, (a, b, _) in enumerate(laps) if a <= ts < b), 3)
            start = laps[min(lap_idx, 2)][0]
            frac = min(0.999, (ts - start) / ((laps[lap_idx][1] - start) if lap_idx < 3 else 100.0))
            sector = 0 if lap_idx == 3 else min(2, int(frac * 3))
            last = laps[lap_idx - 1][2] if lap_idx > 0 else 2147483647
            if ts < 43.5:
                g_flags, own = {"GlobalRed": 1}, 0
            elif lap_idx == 1 and 243.8 <= ts < 252.6:
                g_flags, own = {"GlobalYellow": 1, "GlobalYellow2": 1}, 0
            elif lap_idx == 2 and ts >= 398.0 or lap_idx == 3:
                g_flags, own = {"GlobalChequered": 1}, 0
            elif lap_idx == 2 and ts >= 343.5:
                g_flags, own = {"GlobalWhite": 1}, 0
            else:
                g_flags, own = {"GlobalGreen": 1}, 1 if lap_idx >= 1 and 268.0 <= ts < 276.0 else 0
            pit = 1 if 138.9 <= ts < 194.9 else 0
            fuel -= 0.012
            put("physics", acc_physics(packet_id=1000 + i, fuel_l=fuel, limiter=pit), ts)
            put(
                "graphics",
                acc_graphics(
                    packet_id=i,
                    completed_laps=lap_idx,
                    last_ms=last,
                    best_ms=92202 if lap_idx == 3 else 2147483647,
                    sector=sector,
                    cur_ms=int((ts - start) * 1000),
                    in_pit_lane=pit,
                    distance=ts * 40.0,
                    flag=own,
                    global_flags=g_flags,
                    position=13 if 106.0 <= ts < 145.0 else 20,
                ),
                ts,
            )


def decode_acc(spec=ACC_SPEC) -> DecodeDriver:
    return DecodeDriver(spec.build_decoder())
