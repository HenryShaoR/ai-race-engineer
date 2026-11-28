# AiRaceEngineer: Assetto Corsa Python app that shares every car's timing with the sampler.
#
# AC's own shared memory only describes the player's car. This app reads all cars through
# AC's Python API and writes them to the "acpmf_airaceengineer" shared-memory block about
# 20 times a second. Install with `python -m racing.devtools.install_ac_app`, then enable
# "AiRaceEngineer" as a Python app in Content Manager (or the original launcher's UI Modules).
#
# Runs inside AC's embedded Python 3.3: only built-in modules (struct, mmap; no ctypes) and
# 3.3-compatible syntax.

import mmap
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ac  # noqa: E402  (provided by Assetto Corsa)
import acsys  # noqa: E402

from airaceengineer_block import (  # noqa: E402
    BLOCK_NAME,
    BLOCK_SIZE,
    BLOCK_VERSION,
    CAR,
    HEADER,
    MAX_CARS,
    SEQUENCE_OFFSET,
    car_offset,
)

APP_NAME = "AiRaceEngineer"
WRITE_INTERVAL_S = 0.05

_state = {"mm": None, "seq": 0, "timer": 0.0, "label": None, "error_logged": False, "cars": 0}


def _encode(text):
    return str(text).encode("utf-8")[:63]


def _set_sequence(mm, seq):
    _state["seq"] = seq
    mm[SEQUENCE_OFFSET:SEQUENCE_OFFSET + 4] = (seq & 0x7FFFFFFF).to_bytes(4, "little")


def _car_row(car_id, name):
    cs = acsys.CS
    world = ac.getCarState(car_id, cs.WorldPosition)
    return CAR.pack(
        car_id,
        _encode(ac.getDriverName(car_id)),
        _encode(name),
        int(ac.getCarState(car_id, cs.LapCount)),
        int(ac.getCarState(car_id, cs.LapTime)),
        int(ac.getCarState(car_id, cs.LastLap)),
        int(ac.getCarState(car_id, cs.BestLap)),
        1 if ac.getCarState(car_id, cs.LapInvalidated) else 0,
        1 if ac.isCarInPitline(car_id) else 0,
        1 if ac.isCarInPit(car_id) else 0,
        1 if ac.isConnected(car_id) else 0,
        int(ac.getCarLeaderboardPosition(car_id)),
        int(ac.getCarRealTimeLeaderboardPosition(car_id)),
        float(ac.getCarState(car_id, cs.NormalizedSplinePosition)),
        float(ac.getCarState(car_id, cs.SpeedMS)),
        float(world[0]),
        float(world[1]),
        float(world[2]),
    )


def _write():
    mm = _state["mm"]
    count = min(int(ac.getCarsCount()), MAX_CARS)
    rows = []
    for car_id in range(count):
        name = ac.getCarName(car_id)
        if str(name) == "-1":
            break
        rows.append(_car_row(car_id, name))
    # Read everything first, then write the block between the two seqlock bumps.
    _set_sequence(mm, _state["seq"] + 1)  # odd: writing
    for i, row in enumerate(rows):
        start = car_offset(i)
        mm[start:start + CAR.size] = row
    header = HEADER.pack(BLOCK_VERSION, _state["seq"], len(rows), int(ac.getFocusedCar()))
    mm[0:HEADER.size] = header
    _set_sequence(mm, _state["seq"] + 1)  # even: complete
    _state["cars"] = len(rows)


def acMain(ac_version):
    mm = mmap.mmap(0, BLOCK_SIZE, BLOCK_NAME)
    _state["mm"] = mm
    mm[0:HEADER.size] = HEADER.pack(BLOCK_VERSION, 0, 0, 0)
    app = ac.newApp(APP_NAME)
    ac.setTitle(app, APP_NAME)
    ac.setSize(app, 220, 50)
    _state["label"] = ac.addLabel(app, "AiRaceEngineer: starting")
    ac.setPosition(_state["label"], 10, 25)
    ac.log("AiRaceEngineer: writing %s (%d bytes)" % (BLOCK_NAME, BLOCK_SIZE))
    return APP_NAME


def acUpdate(delta_t):
    _state["timer"] += delta_t
    if _state["timer"] < WRITE_INTERVAL_S or _state["mm"] is None:
        return
    _state["timer"] = 0.0
    try:
        _write()
        if _state["label"] is not None:
            ac.setText(_state["label"], "AiRaceEngineer: %d cars" % _state["cars"])
    except Exception as exc:  # never break AC; log the first failure only
        if not _state["error_logged"]:
            _state["error_logged"] = True
            ac.log("AiRaceEngineer: update failed: %r" % (exc,))
        mm = _state["mm"]
        if mm is not None and _state["seq"] % 2 == 1:
            _set_sequence(mm, _state["seq"] + 1)


def acShutdown():
    mm = _state["mm"]
    _state["mm"] = None
    if mm is None:
        return
    try:
        mm[8:12] = (0).to_bytes(4, "little")  # numCars = 0
        _set_sequence(mm, _state["seq"] + 2)
        mm.close()
    except Exception:
        pass
