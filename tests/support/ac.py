"""Test helpers moved from test_phase4_ac.py."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.games.ac.ac import AC_SPEC
from racing.sampler.games.ac.structs import AcGraphics, AcPhysics, AcStatic
from tests.support.decode import DecodeDriver
from tests.support.structs import fill_struct, set_wstr


def ac_static(*, track: str = "aa_ims", car: str = "rss_gtm_macca_72_evo_v8", sector_count: int = 3) -> bytes:
    st = AcStatic()
    st.sectorCount = sector_count
    set_wstr(st.smVersion, "1.7")
    set_wstr(st.acVersion, "1.16.4")
    set_wstr(st.track, track)
    set_wstr(st.carModel, car)
    st.maxRpm = 7950
    st.maxFuel = 110.0
    st.trackSPlineLength = 4050.354
    return bytes(st)


def ac_graphics(
    *,
    packet_id: int,
    status: int = 2,
    session: int = 0,
    completed_laps: int = 0,
    position: int = 1,
    cur_ms: int = 14235,
    last_ms: int = 0,
    best_ms: int = 0,
    sector: int = 0,
    last_sector_ms: int = 0,
    distance: float = 3.0,
    norm_pos: float = 0.5,
    in_pit: int = 0,
    in_pit_lane: int = 0,
    flag: int = 0,
    session_time_left: float = -14850.0,
) -> bytes:
    g = AcGraphics()
    g.packetId = packet_id
    g.status = status
    g.session = session
    g.completedLaps = completed_laps
    g.position = position
    g.iCurrentTime = cur_ms
    g.iLastTime = last_ms
    g.iBestTime = best_ms
    g.currentSectorIndex = sector
    g.lastSectorTime = last_sector_ms
    g.distanceTraveled = distance
    g.normalizedCarPosition = norm_pos
    g.isInPit = in_pit
    g.isInPitLane = in_pit_lane
    g.flag = flag
    g.sessionTimeLeft = session_time_left
    set_wstr(g.tyreCompound, "Dry (D)")
    return bytes(g)


def ac_physics(
    *,
    packet_id: int,
    fuel_l: float = 49.99,
    gear: int = 2,
    speed: float = 242.9,
    limiter: int = 0,
    **fields: Any,
) -> bytes:
    p = AcPhysics()
    p.packetId = packet_id
    p.fuel = fuel_l
    p.gear = gear
    p.rpms = 7147
    p.speedKmh = speed
    p.pitLimiterOn = limiter
    p.brakeBias = 0.64
    p.airTemp = 29.4
    p.roadTemp = 36.2
    corners = [
        (24.6, 70.0, 58.0, 100.0, 52.0),
        (24.6, 70.0, 59.0, 99.99, 52.0),
        (23.5, 70.0, 61.0, 100.0, 46.0),
        (23.5, 71.0, 64.0, 100.0, 46.0),
    ]
    for i, (press, core, mid, wear, brake) in enumerate(corners):
        p.wheelsPressure[i] = press
        p.tyreCoreTemperature[i] = core
        p.tyreTempM[i] = mid
        p.tyreWear[i] = wear
        p.brakeTemp[i] = brake
    fill_struct(p, fields)  # e.g. carDamage=[...]
    return bytes(p)


def _counter_block(counter: int, size: int = 16) -> bytes:
    return struct.pack("<i", counter) + bytes(size - 4)


def _write_ac_session(path: Path) -> None:
    """Two laps at Indianapolis with a pit-lane pass on lap 1, sampled every 0.5 s."""
    with RecordingWriter(path, game_id="ac", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", ac_static(), 0.0)
        fuel = 49.99
        for i in range(400):
            ts = i * 0.5
            lap = 0 if ts < 87.0 else (1 if ts < 165.0 else 2)
            pit_lane = 1 if 69.5 <= ts < 108.0 else 0
            fuel -= 0.01
            put("physics", ac_physics(packet_id=i + 1, fuel_l=fuel, limiter=pit_lane), ts)
            put(
                "graphics",
                ac_graphics(
                    packet_id=i + 1,
                    completed_laps=lap,
                    last_ms={0: 0, 1: 70442, 2: 77594}[lap],
                    best_ms={0: 0, 1: 70442, 2: 70442}[lap],
                    sector=int(((ts % 80.0) / 80.0) * 3),
                    in_pit_lane=pit_lane,
                    distance=ts * 50.0,
                    norm_pos=(ts % 80.0) / 80.0,
                ),
                ts,
            )


def _write_ac_race(path: Path) -> None:
    """2-lap race, 20 cars: iLastTime updates a frame before completedLaps, the chequered flag
    arrives with the final lap change, then AC teleports the car to the pit box."""
    with RecordingWriter(path, game_id="ac", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        def g(i: int, **kw) -> bytes:
            g_struct = AcGraphics.from_buffer_copy(ac_graphics(packet_id=i, session=2, **kw))
            g_struct.numberOfLaps = 2
            return bytes(g_struct)

        put("static", ac_static(), 0.0)
        frames = [
            (0.0, dict(completed_laps=0, position=19)),
            (40.0, dict(completed_laps=0, position=12, sector=1)),
            (79.51, dict(completed_laps=0, position=12, sector=2, last_ms=66155)),  # time first
            (79.53, dict(completed_laps=1, position=8, last_ms=66155)),
            (79.6, dict(completed_laps=1, position=8, last_ms=66155)),
            (110.0, dict(completed_laps=1, position=8, sector=2, last_ms=66155)),
            (132.99, dict(completed_laps=1, position=8, sector=2, last_ms=53472)),
            (133.00, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (133.05, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (133.10, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (137.97, dict(completed_laps=2, position=8, last_ms=53472, flag=5, in_pit=1, in_pit_lane=1)),
            (138.02, dict(completed_laps=2, position=8, last_ms=53472, flag=5, in_pit=1, in_pit_lane=1)),
        ]
        for i, (ts, kw) in enumerate(frames, start=1):
            put("physics", ac_physics(packet_id=i, fuel_l=40.0 - i * 0.1), ts)
            put("graphics", g(i, distance=ts * 60.0, **kw), ts)


def decode_ac(spec=AC_SPEC) -> DecodeDriver:
    """Fresh AC-family decoder behind a DecodeDriver."""
    return DecodeDriver(spec.build_decoder())
