"""rFactor 2 / Le Mans Ultimate shared-memory structs (sparse ctypes) and block layouts.

Both games publish the rF2 InternalsPlugin structs: rF2 through TheIronWolf's plugin
(``$rFactor2SMMP_*$`` blocks), LMU through its built-in ``LMU_Data`` export. Only the fields
the decoders use are declared, at their byte offsets, with explicit padding between them, so
these are our own definitions, not copies of either SDK header. Offsets were taken from the
layouts that ``racing-layout-check headers`` extracted from LMU's
``Support/SharedMemoryInterface`` headers and the plugin's ``rF2State.h`` (v3.7.15.1). The
optional test ``tests/test_phase5_rf2_layout.py`` re-checks them when those layouts exist
locally.

The per-vehicle structs have the same size in both games. LMU names some of rF2's spare
("expansion") bytes; those fields are marked LMU below and read as zero in rF2. LMU also
inserts ``mDeltaBest`` at 696, moving rF2's battery fields, which are not declared here.
"""

from __future__ import annotations

import ctypes
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

i8, u8, i16, i32 = ctypes.c_int8, ctypes.c_uint8, ctypes.c_int16, ctypes.c_int32
f32, f64, boolean = ctypes.c_float, ctypes.c_double, ctypes.c_bool


def _chars(n: int) -> Any:
    return ctypes.c_char * n


def sparse_struct(name: str, size: int, fields: Sequence[tuple[str, int, Any]]) -> type[ctypes.Structure]:
    """A packed ctypes Structure with ``fields`` at the given offsets and padding elsewhere."""
    out: list[tuple[str, Any]] = []
    pos = 0
    for fname, offset, ctype in sorted(fields, key=lambda f: f[1]):
        if offset < pos:
            raise ValueError(f"{name}.{fname} at {offset} overlaps the previous field (ends {pos})")
        if offset > pos:
            out.append((f"_pad_{pos}", ctypes.c_uint8 * (offset - pos)))
        out.append((fname, ctype))
        pos = offset + ctypes.sizeof(ctype)
    if pos > size:
        raise ValueError(f"{name}: fields end at {pos}, beyond size {size}")
    if pos < size:
        out.append((f"_pad_{pos}", ctypes.c_uint8 * (size - pos)))
    struct_type = type(name, (ctypes.Structure,), {"_pack_": 1, "_fields_": out})
    assert ctypes.sizeof(struct_type) == size, name
    return struct_type


Rf2Wheel = sparse_struct("Rf2Wheel", 260, [
    ("mBrakeTemp", 24, f64),  # Kelvin
    ("mPressure", 120, f64),  # kPa
    ("mTemperature", 128, f64 * 3),  # Kelvin, left/centre/right of the tread
    ("mWear", 152, f64),  # 1.0 = new
    ("mFlat", 177, boolean),
    ("mDetached", 178, boolean),
    ("mTireCarcassTemperature", 204, f64),  # Kelvin
    ("mTireInnerLayerTemperature", 212, f64 * 3),  # Kelvin
    ("mOptimalTemp", 236, f32),  # LMU
    ("mCompoundIndex", 240, u8),  # LMU
    ("mCompoundType", 241, u8),  # LMU
])

Rf2VehicleTelemetry = sparse_struct("Rf2VehicleTelemetry", 1888, [
    ("mID", 0, i32),
    ("mElapsedTime", 12, f64),
    ("mLapNumber", 20, i32),
    ("mLapStartET", 24, f64),
    ("mVehicleName", 32, _chars(64)),
    ("mTrackName", 96, _chars(64)),
    ("mPos", 160, f64 * 3),  # world position, metres (y is up)
    ("mLocalVel", 184, f64 * 3),  # m/s, car coordinates
    ("mGear", 352, i32),  # -1 reverse, 0 neutral, 1+ forward
    ("mEngineRPM", 356, f64),
    ("mFilteredThrottle", 420, f64),  # 0-1, after driving aids
    ("mFilteredBrake", 428, f64),  # 0-1
    ("mFilteredSteering", 436, f64),  # -1 left to 1 right (checked against probe snapshots)
    ("mFuel", 524, f64),  # litres
    ("mEngineMaxRPM", 532, f64),
    ("mOverheating", 541, boolean),
    ("mDetached", 542, boolean),  # any part of the car
    ("mDentSeverity", 544, u8 * 8),  # 8 places around the body: 0 none, 1 some, 2 more
    ("mSpeedLimiter", 604, u8),
    ("mFrontTireCompoundIndex", 606, u8),
    ("mRearTireCompoundIndex", 607, u8),
    ("mFuelCapacity", 608, f64),  # litres
    ("mFrontTireCompoundName", 620, _chars(18)),
    ("mRearTireCompoundName", 638, _chars(18)),
    ("mSpeedLimiterAvailable", 656, u8),
    ("mRearBrakeBias", 664, f64),  # fraction of brake force at the rear
    ("mDeltaBest", 696, f64),  # LMU
    ("mLapInvalidated", 745, boolean),  # LMU (never seen set; lap validity uses mCountLapFlag)
    ("mTC", 750, u8),  # LMU
    ("mTCMax", 751, u8),  # LMU
    ("mABS", 756, u8),  # LMU
    ("mABSMax", 757, u8),  # LMU
    ("mMotorMap", 758, u8),  # LMU
    ("mMotorMapMax", 759, u8),  # LMU
    ("mTrackLimitsSteps", 767, u8),  # LMU
    ("mSoC", 772, f32),  # LMU: battery state of charge, 0-1
    ("mVirtualEnergy", 776, f32),  # LMU: virtual energy remaining, 0-1
    ("mTimeGapCarAhead", 780, f32),  # LMU
    ("mTimeGapCarBehind", 784, f32),  # LMU
    ("mTimeGapPlaceAhead", 788, f32),  # LMU
    ("mTimeGapPlaceBehind", 792, f32),  # LMU
    ("mWheels", 848, Rf2Wheel * 4),  # FL, FR, RL, RR
])

Rf2ScoringInfo = sparse_struct("Rf2ScoringInfo", 548, [
    ("mTrackName", 0, _chars(64)),
    ("mSession", 64, i32),  # 0 test day, 1-4 practice, 5-8 qualifying, 9 warm-up, 10-13 race
    ("mCurrentET", 68, f64),
    ("mEndET", 76, f64),
    ("mMaxLaps", 84, i32),
    ("mLapDist", 88, f64),  # track length, metres
    ("mNumVehicles", 104, i32),
    ("mGamePhase", 108, u8),
    ("mYellowFlagState", 109, i8),  # full-course caution state
    ("mSectorFlag", 110, i8 * 3),  # 11 clear, 1 local yellow; index 0 = sector 1
    ("mStartLight", 113, u8),
    ("mNumRedLights", 114, u8),
    ("mInRealtime", 115, boolean),
    ("mPlayerName", 116, _chars(32)),
    ("mDarkCloud", 212, f64),
    ("mRaining", 220, f64),  # 0-1
    ("mAmbientTemp", 228, f64),  # Celsius
    ("mTrackTemp", 236, f64),  # Celsius
    ("mAvgPathWetness", 332, f64),
    ("mSessionTimeRemaining", 340, f32),  # LMU
    ("mTrackLimitsStepsPerPenalty", 351, u8),  # LMU
    ("mTrackLimitsStepsPerPoint", 352, u8),  # LMU
])

Rf2VehicleScoring = sparse_struct("Rf2VehicleScoring", 584, [
    ("mID", 0, i32),
    ("mDriverName", 4, _chars(32)),
    ("mVehicleName", 36, _chars(64)),
    ("mTotalLaps", 100, i16),  # completed laps
    ("mSector", 102, i8),  # 0 = sector 3, 1 = sector 1, 2 = sector 2
    ("mFinishStatus", 103, i8),  # 0 none, 1 finished, 2 DNF, 3 DQ
    ("mLapDist", 104, f64),
    ("mBestSector1", 128, f64),
    ("mBestSector2", 136, f64),  # cumulative (sector 1 + 2)
    ("mBestLapTime", 144, f64),
    ("mLastSector1", 152, f64),
    ("mLastSector2", 160, f64),
    ("mLastLapTime", 168, f64),  # -1 when the lap was not timed (invalid)
    ("mCurSector1", 176, f64),
    ("mCurSector2", 184, f64),  # cumulative
    ("mNumPitstops", 192, i16),
    ("mNumPenalties", 194, i16),
    ("mIsPlayer", 196, boolean),
    ("mControl", 197, i8),
    ("mInPits", 198, boolean),
    ("mPlace", 199, u8),
    ("mVehicleClass", 200, _chars(32)),
    ("mTimeBehindNext", 232, f64),
    ("mLapsBehindNext", 240, i32),
    ("mTimeBehindLeader", 244, f64),
    ("mLapsBehindLeader", 252, i32),
    ("mLapStartET", 256, f64),
    ("mPitState", 457, u8),  # per game, see rf2.py / lmu.py
    ("mIndividualPhase", 459, u8),
    ("mFlag", 504, u8),  # 0 green, 6 blue
    ("mUnderYellow", 505, boolean),
    ("mCountLapFlag", 506, u8),  # 0 do not count, 1 count lap but not time, 2 count both
    ("mInGarageStall", 507, boolean),
    ("mFuelFraction", 578, u8),  # LMU: fuel / capacity * 255
])


# ----------------------------------------------------------------------------- block layouts


@dataclass(frozen=True)
class Rf2Layout:
    """Where the scoring and telemetry arrays sit in a game's mapped bytes."""

    name: str
    max_vehicles: int
    scoring_info_offset: int
    scoring_vehicles_offset: int
    telemetry_vehicles_offset: int
    telemetry_count_offset: int
    telemetry_count_type: Any
    scoring_size: int
    telemetry_size: int
    # LMU only: telemetry index of the player's car, and whether it is valid.
    player_index_offset: int | None = None
    player_valid_offset: int | None = None
    # LMU's own buffer fills each wheel's compound (mCompoundIndex/mCompoundType); the rF2 plugin does not.
    per_wheel_compounds: bool = False


RF2_VERSION_BLOCK_SIZE = 8  # mVersionUpdateBegin, mVersionUpdateEnd
RF2_MAX_VEHICLES = 128

# rF2 plugin: version block, then mBytesUpdatedHint (int), then the buffer's own fields.
RF2_PLUGIN_LAYOUT = Rf2Layout(
    name="rf2_plugin",
    max_vehicles=RF2_MAX_VEHICLES,
    scoring_info_offset=12,
    scoring_vehicles_offset=12 + ctypes.sizeof(Rf2ScoringInfo),
    telemetry_count_offset=12,
    telemetry_count_type=i32,
    telemetry_vehicles_offset=16,
    scoring_size=12 + ctypes.sizeof(Rf2ScoringInfo) + RF2_MAX_VEHICLES * ctypes.sizeof(Rf2VehicleScoring),
    telemetry_size=16 + RF2_MAX_VEHICLES * ctypes.sizeof(Rf2VehicleTelemetry),
)

LMU_MAX_VEHICLES = 104
_LMU_SCORING = 1632  # SharedMemoryObjectOut.scoring (after generic and paths)
_LMU_TELEMETRY = 128464  # SharedMemoryObjectOut.telemetry

# LMU built-in export: one block (SharedMemoryLayout, 324,824 bytes).
LMU_BUILTIN_LAYOUT = Rf2Layout(
    name="lmu_builtin",
    max_vehicles=LMU_MAX_VEHICLES,
    scoring_info_offset=_LMU_SCORING,
    scoring_vehicles_offset=_LMU_SCORING + 560,  # after scoringInfo and scoringStreamSize
    telemetry_count_offset=_LMU_TELEMETRY,  # activeVehicles (uint8)
    telemetry_count_type=u8,
    telemetry_vehicles_offset=_LMU_TELEMETRY + 4,
    scoring_size=324824,
    telemetry_size=324824,
    player_index_offset=_LMU_TELEMETRY + 1,  # playerVehicleIdx
    player_valid_offset=_LMU_TELEMETRY + 2,  # playerHasVehicle
    per_wheel_compounds=True,
)
# The telemetry array ends at 324,820; the layout struct is padded to 324,824.
assert LMU_BUILTIN_LAYOUT.telemetry_vehicles_offset + LMU_MAX_VEHICLES * ctypes.sizeof(Rf2VehicleTelemetry) == 324820


def _at(struct_type: type[ctypes.Structure], data: bytes, offset: int) -> Any:
    end = offset + ctypes.sizeof(struct_type)
    if len(data) < end:
        chunk = data[offset:end] if len(data) > offset else b""
        return struct_type.from_buffer_copy(chunk.ljust(ctypes.sizeof(struct_type), b"\0"))
    return struct_type.from_buffer_copy(data, offset)


@dataclass
class Rf2View:
    """One decoded snapshot: session info, every car's scoring, telemetry by car id."""

    info: Any
    vehicles: list[Any]
    telemetry: dict[int, Any]
    player: Any | None
    player_telemetry: Any | None
    per_wheel_compounds: bool = False


def parse_view(layout: Rf2Layout, scoring: bytes | None, telemetry: bytes | None) -> Rf2View | None:
    """Parse the scoring (and, if present, telemetry) bytes of one snapshot."""
    if scoring is None:
        return None
    info = _at(Rf2ScoringInfo, scoring, layout.scoring_info_offset)
    count = max(0, min(int(info.mNumVehicles), layout.max_vehicles))
    size = ctypes.sizeof(Rf2VehicleScoring)
    vehicles = [_at(Rf2VehicleScoring, scoring, layout.scoring_vehicles_offset + i * size) for i in range(count)]
    player = next((v for v in vehicles if v.mIsPlayer), None)

    by_id: dict[int, Any] = {}
    player_telemetry = None
    if telemetry is not None:
        t_size = ctypes.sizeof(Rf2VehicleTelemetry)
        raw_count = layout.telemetry_count_type.from_buffer_copy(
            telemetry, layout.telemetry_count_offset
        ).value if len(telemetry) >= layout.telemetry_count_offset + 4 else 0
        t_count = max(0, min(int(raw_count), layout.max_vehicles))
        slots = [_at(Rf2VehicleTelemetry, telemetry, layout.telemetry_vehicles_offset + i * t_size)
                 for i in range(t_count)]
        by_id = {int(t.mID): t for t in slots}
        if layout.player_index_offset is not None and layout.player_valid_offset is not None:
            idx = telemetry[layout.player_index_offset]
            if telemetry[layout.player_valid_offset] and idx < t_count:
                player_telemetry = slots[idx]
        if player_telemetry is None and player is not None:
            player_telemetry = by_id.get(int(player.mID))
    return Rf2View(info=info, vehicles=vehicles, telemetry=by_id, player=player,
                   player_telemetry=player_telemetry, per_wheel_compounds=layout.per_wheel_compounds)
