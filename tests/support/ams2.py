"""Test helpers moved from test_phase5_ams2.py."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.games.ams2.ams2 import AMS2_SPEC
from racing.sampler.games.ams2.structs import (
    Ams2Participant,
    Ams2SharedMemory,
)
from tests.support.structs import fill_struct

K = 273.15


def block(cars: list[dict] | None = None, **kw: Any) -> bytes:
    """A playing race at Interlagos with the player (index 0) and given other cars."""
    sm = Ams2SharedMemory()
    base = dict(mVersion=14, mGameState=2, mSessionState=5, mRaceState=2, mViewedParticipantIndex=0,
                mTranslatedTrackLocation="Interlagos", mTranslatedTrackVariation="GP", mTrackLength=4309.0,
                mCarName="Formula Vintage", mLapsInEvent=10, mFuelLevel=0.5, mFuelCapacity=100.0,
                mSpeed=50.0, mRpm=9000.0, mGear=5, mBrakeBias=0.44, mAmbientTemperature=24.0,
                mTrackTemperature=31.0, mTractionControlSetting=-1, mAntiLockSetting=-1, mBestLapTime=-1.0,
                mCurrentSector1Time=-1.0, mCurrentSector2Time=-1.0, mYellowFlagState=0, mHighestFlagColour=1)
    base.update(kw)
    fill_struct(sm, base)
    for i in range(4):
        sm.mTyreWear[i] = 0.02
        sm.mTyreTempLeft[i], sm.mTyreTempCenter[i], sm.mTyreTempRight[i] = 80.0, 82.0, 84.0
        sm.mTyreCarcassTemp[i] = K + 90.0
        sm.mAirPressure[i] = 26.5 * 6.894757  # kPa, as the game reports it
        sm.mBrakeTempCelsius[i] = 400.0
    ctypes.memmove(ctypes.addressof(sm) + Ams2SharedMemory.mTyreCompound.offset, b"Slick Medium", 12)
    cars = cars if cars is not None else [dict()]
    sm.mNumParticipants = len(cars)
    for i, c in enumerate(cars):
        p = sm.mParticipantInfo[i]
        fill_struct(p, dict(mIsActive=True, mName=f"Driver {i}", mRacePosition=i + 1, mLapsCompleted=2,
                     mCurrentLap=3, mCurrentSector=0, mCurrentLapDistance=1000.0))
        fill_struct(p, {k: v for k, v in c.items() if hasattr(Ams2Participant, k)})
        sm.mLastLapTimes[i] = c.get("last", 90.0 + i)
        sm.mFastestLapTimes[i] = c.get("best", 89.0 + i)
        sm.mPitModes[i] = c.get("pit", 0)
        sm.mLapsInvalidated[i] = c.get("invalid", False)
    return bytes(sm)


def decode(data: bytes, decoder: Any = None, ts: float = 1.0, seq: int = 1) -> Any:
    decoder = decoder or AMS2_SPEC.build_decoder()
    return decoder.decode(RawSnapshot(timestamp_s=ts, slots={"data": RawSlot("data", data, ts, seq)}))


def ams2_native_events(frames: list[dict]) -> list:
    decoder = AMS2_SPEC.build_decoder()
    out = []
    for i, kw in enumerate(frames):
        out.extend(decode(block(**kw), decoder, ts=float(i), seq=i + 1).native_events)
    return out


def write_ams2_race(path: Path, timed: bool = False) -> None:
    """3-lap race, 2 cars, 100 s laps; a drive-through issued on lap 1 and served on lap 2.
    ``timed``: a 10-minute race plus one lap instead (times in seconds, as seen live)."""
    session = dict(mSessionDuration=600.0, mSessionAdditionalLaps=1, mLapsInEvent=0) if timed else dict(mLapsInEvent=3)
    with RecordingWriter(path, game_id="ams2", transport="shm") as w:
        for i in range(300):
            t = float(i)
            laps = int(t // 100)
            pit = 1 if 150 <= t < 156 else (3 if 156 <= t < 162 else 0)
            schedule = 5 if 60 <= t < 160 else 0
            cars = [dict(mLapsCompleted=laps, mCurrentLapDistance=(t % 100) * 43.0, mRacePosition=2, pit=pit),
                    dict(mLapsCompleted=laps, mCurrentLapDistance=min(4300.0, (t % 100) * 43.0 + 100.0), mRacePosition=1)]
            data = block(cars, mLastLapTime=100.0 if laps else 0.0, mBestLapTime=100.0 if laps else -1.0,
                         mCurrentTime=t % 100, mPitMode=pit, mPitSchedule=schedule,
                         mHighestFlagColour=6 if 40 <= t < 46 else 1, mFuelLevel=0.5 - t * 0.0005,
                         mEventTimeRemaining=600.0 - t if timed else -1.0, **session)
            w.write_slot("data", data, t, i + 1)
