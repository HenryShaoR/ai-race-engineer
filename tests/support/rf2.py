"""Test helpers moved from test_phase5_rf2.py."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

from racing.app.harness.repositories.base import SampleRecord
from racing.common.canonical import FuelState, OwnCarState
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.decoders.maps.lmu import LMU_SPEC
from racing.sampler.decoders.maps.rf2 import RF2_SPEC
from racing.sampler.decoders.maps.rf2_structs import (
    LMU_BUILTIN_LAYOUT,
    RF2_PLUGIN_LAYOUT,
    Rf2Layout,
    Rf2ScoringInfo,
    Rf2VehicleScoring,
    Rf2VehicleTelemetry,
)
from tests.support.structs import fill_struct

K = 273.15


def info(**kw: Any) -> Rf2ScoringInfo:
    base = dict(mTrackName="Zandvoort 2021", mSession=10, mCurrentET=100.0, mEndET=0.0, mMaxLaps=5,
                mLapDist=4245.6, mGamePhase=5, mSectorFlag=[11, 11, 11], mInRealtime=True,
                mAmbientTemp=16.9, mTrackTemp=25.1)
    base.update(kw)
    return fill_struct(Rf2ScoringInfo(), base)


def car(car_id: int, place: int, **kw: Any) -> Rf2VehicleScoring:
    base = dict(mID=car_id, mPlace=place, mDriverName=f"Driver {car_id}", mTotalLaps=1, mSector=1,
                mLapDist=1000.0, mLastLapTime=110.0 + place, mBestLapTime=110.0 + place,
                mTimeBehindLeader=(place - 1) * 1.5, mTimeBehindNext=1.5 if place > 1 else 0.0,
                mCountLapFlag=2, mLapStartET=60.0)
    base.update(kw)
    return fill_struct(Rf2VehicleScoring(), base)


def tel(car_id: int, **kw: Any) -> Rf2VehicleTelemetry:
    t = fill_struct(Rf2VehicleTelemetry(), dict(mID=car_id, mGear=4, mEngineRPM=6339.0, mFuel=18.8,
                                          mFuelCapacity=26.5, mRearBrakeBias=0.44,
                                          mFrontTireCompoundName="Slicks Road", mLocalVel=[0.0, 0.0, -50.0]))
    for w in t.mWheels:
        fill_struct(w, dict(mWear=0.98, mTemperature=[K + 60.0, K + 62.0, K + 64.0], mTireCarcassTemperature=K + 70.0,
                      mPressure=138.0, mBrakeTemp=K + 300.0))
    return fill_struct(t, kw)


def _put(buf: bytearray, offset: int, struct_obj: Any) -> None:
    raw = bytes(struct_obj)
    buf[offset:offset + len(raw)] = raw


def _write_arrays(layout: Rf2Layout, scoring: bytearray, telemetry: bytearray, si: Any,
                  vehicles: list[Any], telems: list[Any]) -> None:
    si.mNumVehicles = len(vehicles)
    _put(scoring, layout.scoring_info_offset, si)
    for i, v in enumerate(vehicles):
        _put(scoring, layout.scoring_vehicles_offset + i * ctypes.sizeof(Rf2VehicleScoring), v)
    count = layout.telemetry_count_type(len(telems))
    _put(telemetry, layout.telemetry_count_offset, count)
    for i, t in enumerate(telems):
        _put(telemetry, layout.telemetry_vehicles_offset + i * ctypes.sizeof(Rf2VehicleTelemetry), t)


def rf2_blocks(si: Any, vehicles: list[Any], telems: list[Any], version: int = 1) -> tuple[bytes, bytes]:
    layout = RF2_PLUGIN_LAYOUT
    scoring, telemetry = bytearray(layout.scoring_size), bytearray(layout.telemetry_size)
    _write_arrays(layout, scoring, telemetry, si, vehicles, telems)
    for b in (scoring, telemetry):
        b[0:8] = version.to_bytes(4, "little") * 2
    return bytes(scoring), bytes(telemetry)


def lmu_block(si: Any, vehicles: list[Any], telems: list[Any], player_idx: int | None) -> bytes:
    layout = LMU_BUILTIN_LAYOUT
    data = bytearray(layout.scoring_size)
    _write_arrays(layout, data, data, si, vehicles, telems)
    if player_idx is not None:
        data[layout.player_index_offset] = player_idx
        data[layout.player_valid_offset] = 1
    return bytes(data)


def rf2_snapshot(scoring: bytes, telemetry: bytes, ts: float, seq: int) -> RawSnapshot:
    return RawSnapshot(timestamp_s=ts, slots={
        "scoring": RawSlot("scoring", scoring, ts, seq), "telemetry": RawSlot("telemetry", telemetry, ts, seq + 1)})


def decode_rf2(si: Any, vehicles: list[Any], telems: list[Any], decoder: Any = None, ts: float = 100.0,
               seq: int = 1) -> Any:
    decoder = decoder or RF2_SPEC.build_decoder()
    return decoder.decode(rf2_snapshot(*rf2_blocks(si, vehicles, telems), ts, seq))


def _lmu_cars() -> tuple[list[Any], list[Any]]:
    vehicles = [car(5, 1, mDriverName="Nicky Catsburg"), car(0, 2, mIsPlayer=True, mPitState=4)]
    telems = [tel(5), tel(0, mVirtualEnergy=0.966, mSoC=0.5, mTC=6, mTCMax=11, mABS=0, mABSMax=0,
                           mMotorMap=1, mMotorMapMax=1, mTrackLimitsSteps=11, mFrontTireCompoundName="Medium")]
    return vehicles, telems


def _write_rf2_race(path: Path) -> None:
    """Formation, green, a local yellow, lap 1 ends in the pit lane with a stop, finish."""
    with RecordingWriter(path, game_id="rf2", transport="shm") as w:
        seq = 0
        rival = car(4, 1)
        for i in range(260):
            et = i * 1.0
            phase = 3 if et < 10 else (5 if et < 250 else 8)
            laps = 0 if et < 110 else (1 if et < 200 else 2)
            pit = 2 if 105 <= et < 112 else (3 if 112 <= et < 130 else (4 if 130 <= et < 140 else 0))
            sectors = [1, 11, 11] if 40 <= et < 46 else [11, 11, 11]
            me = car(0, 2, mIsPlayer=True, mTotalLaps=laps, mLapStartET={0: 10.0, 1: 110.0, 2: 200.0}[laps],
                     mLastLapTime={0: 0.0, 1: 100.0, 2: 90.0}[laps], mBestLapTime={0: -1.0, 1: 100.0, 2: 90.0}[laps],
                     mInPits=pit > 0, mPitState=pit, mNumPitstops=1 if et >= 140 else 0,
                     mLapDist=(et % 100) * 40.0, mCountLapFlag=2)
            rival.mTotalLaps = laps
            si = info(mCurrentET=et, mGamePhase=phase, mSectorFlag=sectors, mMaxLaps=2)
            fuel = 20.0 - et * 0.01 + (5.0 if et >= 120 else 0.0)
            scoring, telemetry = rf2_blocks(si, [rival, me], [tel(4), tel(0, mFuel=fuel)], version=i + 1)
            for ch, data in (("scoring", scoring), ("telemetry", telemetry)):
                seq += 1
                w.write_slot(ch, data, et, seq)


def _rf2_events(states: list[dict]) -> list:
    decoder = RF2_SPEC.build_decoder()
    out = []
    for i, kw in enumerate(states):
        frame = decoder.decode(rf2_snapshot(*rf2_blocks(info(mCurrentET=10.0 + i), [car(0, 1, mIsPlayer=True, **kw)],
                                                       [tel(0)]), 10.0 + i, 2 * i + 1))
        out.extend(frame.native_events)
    return out


def _lmu_events(states: list[tuple[dict, dict]]) -> list:
    decoder = LMU_SPEC.build_decoder()
    out = []
    for i, (scoring_kw, tel_kw) in enumerate(states):
        data = lmu_block(info(mCurrentET=10.0 + i, mTrackLimitsStepsPerPoint=4, mTrackLimitsStepsPerPenalty=20),
                         [car(0, 1, mIsPlayer=True, **scoring_kw)], [tel(0, **tel_kw)], player_idx=0)
        frame = decoder.decode(RawSnapshot(timestamp_s=10.0 + i, slots={"data": RawSlot("data", data, 10.0 + i, i + 1)}))
        out.extend(frame.native_events)
    return out


def _sample(i: int, lap: int, energy: float, in_pits: bool = False) -> SampleRecord:
    return SampleRecord(id=i, session_id=1, lap_number=lap, sector=1, recorded_at=float(i), game_time_s=None,
                        own_car=OwnCarState(in_pits=in_pits), fuel=FuelState(virtual_energy_pct=energy))


def _write_lmu_timed_race(path: Path) -> None:
    """Timed 600 s race at 100 s laps: a drive-through on lap 3, track limits, energy limited."""
    with RecordingWriter(path, game_id="lmu", transport="shm") as w:
        for i in range(390):
            et = float(i)
            laps = int(et // 100)
            pit = 2 if 250 <= et < 262 else 0
            penalties = 1 if 150 <= et < 262 else 0
            steps = 0 if et < 130 else (4 if et < 300 else 8)
            me = car(0, 1, mIsPlayer=True, mTotalLaps=laps, mLapStartET=laps * 100.0,
                     mLastLapTime=100.0 if laps else 0.0, mBestLapTime=100.0 if laps else -1.0,
                     mLapDist=(et % 100) * 35.0, mInPits=pit > 0, mPitState=pit, mNumPenalties=penalties)
            si = info(mTrackName="Bahrain Outer Circuit", mLapDist=3500.0, mCurrentET=et, mMaxLaps=2147483647,
                      mSessionTimeRemaining=600.0 - et, mTrackLimitsStepsPerPoint=4, mTrackLimitsStepsPerPenalty=20)
            me_tel = tel(0, mFuel=80.0 - et * 0.01, mFuelCapacity=120.0, mVirtualEnergy=1.0 - 0.015 * et / 100.0,
                         mTrackLimitsSteps=steps, mFrontTireCompoundName="Medium")
            w.write_slot("data", lmu_block(si, [me], [me_tel], player_idx=0), et, i + 1)


def _penalty_event(**payload: object):
    from racing.app.harness.records import EventRecord

    return EventRecord(id=1, session_id=1, type="penalty_issued", priority=2, lap=2, created_at=0.0,
                       payload={"is_player": True, **payload})
