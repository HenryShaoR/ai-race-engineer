"""Automobilista 2 shared memory (Project CARS 2 layout, version 14): sparse ctypes.

AMS2 publishes one block, ``$pcars2$`` (Options > System > Shared Memory = "Project CARS 2").
Only the fields the decoder uses are declared, at their byte offsets with padding between
them; offsets come from the layout ``racing-layout-check headers --game ams2`` extracted from
the community copy of the game's ``SharedMemory.h`` (v14, 20,700 bytes, default alignment).
The header itself is copyrighted (MWL) and is not part of this repository.

Units (checked live in the demo; the header comments differ where noted): lap/sector times in
seconds (unset -1 or 0), mEventTimeRemaining and mSessionDuration in seconds (header: ms and
minutes), speeds in m/s, fuel level 0-1 of mFuelCapacity litres, tyre wear 0-1 (0 = new), brake
and overall tyre temperatures in Celsius, tread/carcass temperatures in Kelvin, pressures in kPa
(header: PSI), mBrakeBias the rear share.
"""

from __future__ import annotations

import ctypes

from racing.sampler.games.rf2.structs import sparse_struct

u32, i32, f32, boolean = ctypes.c_uint32, ctypes.c_int32, ctypes.c_float, ctypes.c_bool
PARTICIPANTS_MAX = 64
STRING_MAX = 64
SHARED_MEMORY_VERSION = 14
SHARED_MEMORY_SIZE = 20700
SEQUENCE_OFFSET = 7320  # mSequenceNumber: odd while the game writes

Ams2Participant = sparse_struct("Ams2Participant", 100, [
    ("mIsActive", 0, boolean),
    ("mName", 1, ctypes.c_char * STRING_MAX),
    ("mWorldPosition", 68, f32 * 3),
    ("mCurrentLapDistance", 80, f32),  # metres
    ("mRacePosition", 84, u32),  # 1-based, 0 unset
    ("mLapsCompleted", 88, u32),
    ("mCurrentLap", 92, u32),
    ("mCurrentSector", 96, i32),  # unset -1
])

_N = PARTICIPANTS_MAX
Ams2SharedMemory = sparse_struct("Ams2SharedMemory", SHARED_MEMORY_SIZE, [
    ("mVersion", 0, u32),
    ("mBuildVersionNumber", 4, u32),
    ("mGameState", 8, u32),
    ("mSessionState", 12, u32),
    ("mRaceState", 16, u32),
    ("mViewedParticipantIndex", 20, i32),
    ("mNumParticipants", 24, i32),
    ("mParticipantInfo", 28, Ams2Participant * _N),
    ("mCarName", 6444, ctypes.c_char * STRING_MAX),
    ("mCarClassName", 6508, ctypes.c_char * STRING_MAX),
    ("mLapsInEvent", 6572, u32),
    ("mTrackLocation", 6576, ctypes.c_char * STRING_MAX),
    ("mTrackVariation", 6640, ctypes.c_char * STRING_MAX),
    ("mTrackLength", 6704, f32),
    ("mLapInvalidated", 6712, boolean),
    ("mBestLapTime", 6716, f32),
    ("mLastLapTime", 6720, f32),
    ("mCurrentTime", 6724, f32),
    ("mSplitTimeAhead", 6728, f32),
    ("mSplitTimeBehind", 6732, f32),
    ("mEventTimeRemaining", 6740, f32),
    ("mCurrentSector1Time", 6752, f32),
    ("mCurrentSector2Time", 6756, f32),
    ("mCurrentSector3Time", 6760, f32),
    ("mHighestFlagColour", 6800, u32),
    ("mHighestFlagReason", 6804, u32),
    ("mPitMode", 6808, u32),
    ("mPitSchedule", 6812, u32),
    ("mCarFlags", 6816, u32),
    ("mFuelLevel", 6840, f32),
    ("mFuelCapacity", 6844, f32),
    ("mSpeed", 6848, f32),
    ("mRpm", 6852, f32),
    ("mMaxRPM", 6856, f32),
    ("mBrake", 6860, f32),  # 0-1, as the car receives it
    ("mThrottle", 6864, f32),
    ("mSteering", 6872, f32),  # -1 left to 1 right (checked against probe snapshots)  # 0-1
    ("mGear", 6876, i32),
    ("mTyreTemp", 7072, f32 * 4),  # Celsius (fallback for the L/C/R temperatures)
    ("mTyreWear", 7136, f32 * 4),
    ("mSuspensionDamage", 7168, f32 * 4),  # 0-1 per corner
    ("mBrakeTempCelsius", 7184, f32 * 4),
    ("mTyreCarcassTemp", 7232, f32 * 4),  # Kelvin
    ("mAeroDamage", 7284, f32),  # 0-1
    ("mEngineDamage", 7288, f32),  # 0-1
    ("mAmbientTemperature", 7292, f32),
    ("mTrackTemperature", 7296, f32),
    ("mRainDensity", 7300, f32),
    ("mSequenceNumber", SEQUENCE_OFFSET, u32),
    ("mAirPressure", 7372, f32 * 4),  # PSI
    ("mFastestLapTimes", 8944, f32 * _N),
    ("mLastLapTimes", 9200, f32 * _N),
    ("mLapsInvalidated", 9456, boolean * _N),
    ("mRaceStates", 9520, u32 * _N),
    ("mPitModes", 9776, u32 * _N),
    ("mEnforcedPitStopLap", 19248, i32),
    ("mTranslatedTrackLocation", 19252, ctypes.c_char * STRING_MAX),
    ("mTranslatedTrackVariation", 19316, ctypes.c_char * STRING_MAX),
    ("mBrakeBias", 19380, f32),
    ("mTyreCompound", 19388, (ctypes.c_char * 40) * 4),
    ("mPitSchedules", 19548, u32 * _N),
    ("mHighestFlagColours", 19804, u32 * _N),
    ("mSessionDuration", 20576, f32),  # seconds live (600 for 10 min); 0 for a lap race
    ("mSessionAdditionalLaps", 20580, i32),
    ("mTyreTempLeft", 20584, f32 * 4),
    ("mTyreTempCenter", 20600, f32 * 4),
    ("mTyreTempRight", 20616, f32 * 4),
    ("mDrsState", 20632, u32),
    ("mAntiLockSetting", 20660, i32),  # -1 unset
    ("mTractionControlSetting", 20664, i32),  # -1 unset
    ("mYellowFlagState", 20688, i32),
])


def parse(data: bytes) -> Ams2SharedMemory:
    if len(data) < SHARED_MEMORY_SIZE:
        data = data.ljust(SHARED_MEMORY_SIZE, b"\0")
    return Ams2SharedMemory.from_buffer_copy(data)
