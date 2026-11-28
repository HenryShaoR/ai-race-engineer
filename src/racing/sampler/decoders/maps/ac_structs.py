"""Shared-memory struct layouts for Assetto Corsa (AC) and Assetto Corsa Competizione (ACC).

Both games publish ``Local\\acpmf_physics``, ``Local\\acpmf_graphics`` and ``Local\\acpmf_static``
with 4-byte packing. Layouts follow the published SDK headers and are verified against recorded
fixtures.

"ACC extends AC" holds where ACC's block is a prefix-compatible superset of AC's:
- physics: ACC appends fields after AC's layout -> ``AccPhysics(AcPhysics)``.
- static:  ACC appends fields after AC's layout -> ``AccStatic(AcStatic)``.
- graphics: ACC inserts ``activeCars`` and per-car arrays at offset 252, so only the first
  252 bytes are shared. ``AccGraphics`` is its own struct built on a shared prefix.
"""

from __future__ import annotations

import ctypes

_f = ctypes.c_float
_i = ctypes.c_int32

F4 = _f * 4
F3 = _f * 3


def _wchars(n: int) -> type[ctypes.Array]:
    # ctypes.c_wchar is 4 bytes on Linux, so use uint16 arrays to keep layouts portable for tests.
    return ctypes.c_uint16 * n


def wstr(arr: ctypes.Array) -> str:
    """Decode a fixed-size UTF-16 (uint16) array to str, stopping at the first NUL."""
    raw = bytes(arr)
    for i in range(0, len(raw), 2):
        if raw[i] == 0 and raw[i + 1] == 0:
            raw = raw[:i]
            break
    return raw.decode("utf-16-le", errors="replace")


# --------------------------------------------------------------------------- physics

class AcPhysics(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("packetId", _i),                 # 0
        ("gas", _f),
        ("brake", _f),
        ("fuel", _f),                     # 12, litres
        ("gear", _i),                     # 16, 0=R 1=N 2=1st
        ("rpms", _i),
        ("steerAngle", _f),
        ("speedKmh", _f),                 # 28
        ("velocity", F3),
        ("accG", F3),
        ("wheelSlip", F4),
        ("wheelLoad", F4),
        ("wheelsPressure", F4),           # 88, psi
        ("wheelAngularSpeed", F4),
        ("tyreWear", F4),                 # 120
        ("tyreDirtyLevel", F4),
        ("tyreCoreTemperature", F4),      # 152
        ("camberRAD", F4),
        ("suspensionTravel", F4),
        ("drs", _f),                      # 200
        ("tc", _f),
        ("heading", _f),
        ("pitch", _f),
        ("roll", _f),
        ("cgHeight", _f),
        ("carDamage", _f * 5),            # 224
        ("numberOfTyresOut", _i),         # 244
        ("pitLimiterOn", _i),             # 248
        ("abs", _f),
        ("kersCharge", _f),
        ("kersInput", _f),
        ("autoShifterOn", _i),
        ("rideHeight", _f * 2),
        ("turboBoost", _f),
        ("ballast", _f),
        ("airDensity", _f),
        ("airTemp", _f),                  # 288
        ("roadTemp", _f),                 # 292
        ("localAngularVel", F3),
        ("finalFF", _f),
        ("performanceMeter", _f),
        ("engineBrake", _i),
        ("ersRecoveryLevel", _i),
        ("ersPowerLevel", _i),
        ("ersHeatCharging", _i),
        ("ersIsCharging", _i),
        ("kersCurrentKJ", _f),
        ("drsAvailable", _i),
        ("drsEnabled", _i),
        ("brakeTemp", F4),                # 348
        ("clutch", _f),
        ("tyreTempI", F4),                # 368
        ("tyreTempM", F4),                # 384
        ("tyreTempO", F4),                # 400
        ("isAIControlled", _i),
        ("tyreContactPoint", F3 * 4),
        ("tyreContactNormal", F3 * 4),
        ("tyreContactHeading", F3 * 4),
        ("brakeBias", _f),                # 564
        ("localVelocity", F3),            # 568
        ("P2PActivations", _i),           # 580
        ("P2PStatus", _i),
        ("currentMaxRpm", _i),            # 588
        ("mz", F4),
        ("fx", F4),
        ("fy", F4),
        ("slipRatio", F4),
        ("slipAngle", F4),
        ("tcinAction", _i),
        ("absInAction", _i),
        ("suspensionDamage", F4),
        ("tyreTemp", F4),                 # 696
    ]


class AccPhysics(AcPhysics):
    _pack_ = 4
    _fields_ = [
        ("waterTemp", _f),                # 712
        ("brakePressure", F4),
        ("frontBrakeCompound", _i),
        ("rearBrakeCompound", _i),
        ("padLife", F4),
        ("discLife", F4),
        ("ignitionOn", _i),
        ("starterEngineOn", _i),
        ("isEngineRunning", _i),
        ("kerbVibration", _f),
        ("slipVibrations", _f),
        ("gVibrations", _f),
        ("absVibrations", _f),            # 796
    ]


# --------------------------------------------------------------------------- graphics

_GRAPHICS_PREFIX = [
    ("packetId", _i),                     # 0
    ("status", _i),                       # 4: 0 off, 1 replay, 2 live, 3 pause
    ("session", _i),                      # 8: session type enum
    ("currentTime", _wchars(15)),         # 12
    ("lastTime", _wchars(15)),            # 42
    ("bestTime", _wchars(15)),            # 72
    ("split", _wchars(15)),               # 102
    ("completedLaps", _i),                # 132
    ("position", _i),                     # 136
    ("iCurrentTime", _i),                 # 140, ms
    ("iLastTime", _i),
    ("iBestTime", _i),
    ("sessionTimeLeft", _f),              # 152, ms
    ("distanceTraveled", _f),
    ("isInPit", _i),                      # 160
    ("currentSectorIndex", _i),
    ("lastSectorTime", _i),
    ("numberOfLaps", _i),
    ("tyreCompound", _wchars(33)),        # 176
    ("replayTimeMultiplier", _f),         # 244
    ("normalizedCarPosition", _f),        # 248
]


class AcGraphics(ctypes.Structure):
    _pack_ = 4
    _fields_ = _GRAPHICS_PREFIX + [
        ("carCoordinates", F3),           # 252
        ("penaltyTime", _f),              # 264
        ("flag", _i),                     # 268
        ("idealLineOn", _i),
        ("isInPitLane", _i),              # 276
        ("surfaceGrip", _f),
        ("mandatoryPitDone", _i),
        ("windSpeed", _f),
        ("windDirection", _f),
        ("isSetupMenuVisible", _i),
        ("mainDisplayIndex", _i),
        ("secondaryDisplayIndex", _i),
        ("TC", _i),
        ("TCCut", _i),
        ("EngineMap", _i),
        ("ABS", _i),
        ("fuelXLap", _f),
        ("rainLights", _i),
        ("flashingLights", _i),
        ("lightsStage", _i),
        ("exhaustTemperature", _f),
        ("wiperLV", _i),
        ("DriverStintTotalTimeLeft", _i),
        ("DriverStintTimeLeft", _i),
        ("rainTyres", _i),
    ]


class AccGraphics(ctypes.Structure):
    _pack_ = 4
    _fields_ = _GRAPHICS_PREFIX + [
        ("activeCars", _i),               # 252
        ("carCoordinates", F3 * 60),
        ("carID", _i * 60),
        ("playerCarID", _i),              # 1216
        ("penaltyTime", _f),
        ("flag", _i),                     # 1224
        ("penalty", _i),
        ("idealLineOn", _i),
        ("isInPitLane", _i),              # 1236
        ("surfaceGrip", _f),
        ("mandatoryPitDone", _i),
        ("windSpeed", _f),
        ("windDirection", _f),
        ("isSetupMenuVisible", _i),
        ("mainDisplayIndex", _i),
        ("secondaryDisplayIndex", _i),
        ("TC", _i),
        ("TCCut", _i),
        ("EngineMap", _i),
        ("ABS", _i),
        ("fuelXLap", _f),                 # 1284
        ("rainLights", _i),
        ("flashingLights", _i),
        ("lightsStage", _i),
        ("exhaustTemperature", _f),
        ("wiperLV", _i),
        ("DriverStintTotalTimeLeft", _i),
        ("DriverStintTimeLeft", _i),
        ("rainTyres", _i),
        ("sessionIndex", _i),             # 1320
        ("usedFuel", _f),
        ("deltaLapTime", _wchars(15)),
        ("iDeltaLapTime", _i),
        ("estimatedLapTime", _wchars(15)),
        ("iEstimatedLapTime", _i),
        ("isDeltaPositive", _i),
        ("iSplit", _i),
        ("isValidLap", _i),               # 1408
        ("fuelEstimatedLaps", _f),
        ("trackStatus", _wchars(33)),
        ("missingMandatoryPits", _i),
        ("Clock", _f),
        ("directionLightsLeft", _i),
        ("directionLightsRight", _i),
        ("GlobalYellow", _i),             # 1500
        ("GlobalYellow1", _i),
        ("GlobalYellow2", _i),
        ("GlobalYellow3", _i),
        ("GlobalWhite", _i),
        ("GlobalGreen", _i),
        ("GlobalChequered", _i),
        ("GlobalRed", _i),
        ("mfdTyreSet", _i),
        ("mfdFuelToAdd", _f),
        ("mfdTyrePressureLF", _f),
        ("mfdTyrePressureRF", _f),
        ("mfdTyrePressureLR", _f),
        ("mfdTyrePressureRR", _f),
        ("trackGripStatus", _i),
        ("rainIntensity", _i),
        ("rainIntensityIn10min", _i),
        ("rainIntensityIn30min", _i),
        ("currentTyreSet", _i),
        ("strategyTyreSet", _i),
        ("gapAhead", _i),
        ("gapBehind", _i),                # 1584
    ]


# --------------------------------------------------------------------------- static

class AcStatic(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("smVersion", _wchars(15)),       # 0
        ("acVersion", _wchars(15)),       # 30
        ("numberOfSessions", _i),         # 60
        ("numCars", _i),
        ("carModel", _wchars(33)),        # 68
        ("track", _wchars(33)),           # 134
        ("playerName", _wchars(33)),
        ("playerSurname", _wchars(33)),
        ("playerNick", _wchars(33)),
        ("sectorCount", _i),              # 400
        ("maxTorque", _f),
        ("maxPower", _f),
        ("maxRpm", _i),
        ("maxFuel", _f),                  # 416, litres
        ("suspensionMaxTravel", F4),
        ("tyreRadius", F4),
        ("maxTurboBoost", _f),
        ("deprecated_1", _f),
        ("deprecated_2", _f),
        ("penaltiesEnabled", _i),
        ("aidFuelRate", _f),
        ("aidTireRate", _f),
        ("aidMechanicalDamage", _f),
        ("aidAllowTyreBlankets", _i),
        ("aidStability", _f),
        ("aidAutoClutch", _i),
        ("aidAutoBlip", _i),
        ("hasDRS", _i),
        ("hasERS", _i),
        ("hasKERS", _i),
        ("kersMaxJ", _f),
        ("engineBrakeSettingsCount", _i),
        ("ersPowerControllerCount", _i),
        ("trackSPlineLength", _f),        # 520, metres
        ("trackConfiguration", _wchars(33)),
        ("ersMaxJ", _f),                  # 592
        ("isTimedRace", _i),
        ("hasExtraLap", _i),
        ("carSkin", _wchars(33)),         # 604
        ("reversedGridPositions", _i),    # 672
        ("PitWindowStart", _i),
        ("PitWindowEnd", _i),             # 680
    ]


class AccStatic(AcStatic):
    _pack_ = 4
    _fields_ = [
        ("isOnline", _i),                 # 684
        ("dryTyresName", _wchars(33)),
        ("wetTyresName", _wchars(33)),
    ]


# --------------------------------------------------------------------------- AiRaceEngineer AC app
# Written by integrations/assettocorsa/apps/python/AiRaceEngineer (Local\acpmf_airaceengineer).
# Must stay identical to that app's airaceengineer_block.py (checked by a test).

AC_APP_BLOCK_NAME = "Local\\acpmf_airaceengineer"
AC_APP_BLOCK_VERSION = 1
AC_APP_MAX_CARS = 64


class AcAppCar(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("carId", _i),
        ("driverName", ctypes.c_char * 64),
        ("carModel", ctypes.c_char * 64),
        ("lapCount", _i),
        ("currentLapMs", _i),
        ("lastLapMs", _i),
        ("bestLapMs", _i),
        ("lapInvalid", ctypes.c_uint8),
        ("inPitline", ctypes.c_uint8),
        ("inPit", ctypes.c_uint8),
        ("connected", ctypes.c_uint8),
        ("leaderboardPos", _i),
        ("realtimePos", _i),
        ("spline", _f),
        ("speedMs", _f),
        ("world", F3),
    ]


class AcAppBlock(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("version", _i),
        ("sequence", _i),  # seqlock: odd while the app writes
        ("numCars", _i),
        ("focusedCar", _i),
        ("cars", AcAppCar * AC_APP_MAX_CARS),
    ]


def cstr(raw: bytes) -> str:
    """Decode a NUL-padded UTF-8 char array."""
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


AC_STRUCTS: dict[str, type[ctypes.Structure]] = {
    "physics": AcPhysics,
    "graphics": AcGraphics,
    "static": AcStatic,
}

ACC_STRUCTS: dict[str, type[ctypes.Structure]] = {
    "physics": AccPhysics,
    "graphics": AccGraphics,
    "static": AccStatic,
}


def parse_block(struct_type: type[ctypes.Structure], data: bytes) -> ctypes.Structure:
    """Parse a copied block; pads with zeros if the recording kept fewer bytes than the struct."""
    size = ctypes.sizeof(struct_type)
    if len(data) < size:
        data = data + bytes(size - len(data))
    return struct_type.from_buffer_copy(data[:size])
