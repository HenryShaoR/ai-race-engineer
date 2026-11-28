"""Phase 5 step 2: rFactor 2 and Le Mans Ultimate decoders with synthetic blocks.

Values follow the live probes (rF2 at Zandvoort, LMU at Bahrain); recordings are not
committed, so blocks are built from the sparse structs here.
"""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
from typing import Any

import pytest

from racing.app.harness import LocalHarness
from racing.common.canonical import FlagType, Provenance, SafetyCarStatus, SessionType
from racing.common.config import load_config
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.decoders.maps.lmu import LMU_PLUGIN_SPEC, LMU_SPEC, LmuSpec
from racing.sampler.decoders.maps.rf2 import RF2_SPEC, session_type_for
from racing.sampler.decoders.maps.rf2_structs import (
    LMU_BUILTIN_LAYOUT,
    RF2_PLUGIN_LAYOUT,
    Rf2Layout,
    Rf2ScoringInfo,
    Rf2VehicleScoring,
    Rf2VehicleTelemetry,
    Rf2Wheel,
)
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

K = 273.15


def _fill(obj: Any, values: dict[str, Any]) -> Any:
    for name, value in values.items():
        if isinstance(value, str):
            value = value.encode("utf-8")
        if isinstance(value, (list, tuple)):
            arr = getattr(obj, name)
            for i, v in enumerate(value):
                arr[i] = v
        else:
            setattr(obj, name, value)
    return obj


def info(**kw: Any) -> Rf2ScoringInfo:
    base = dict(mTrackName="Zandvoort 2021", mSession=10, mCurrentET=100.0, mEndET=0.0, mMaxLaps=5,
                mLapDist=4245.6, mGamePhase=5, mSectorFlag=[11, 11, 11], mInRealtime=True,
                mAmbientTemp=16.9, mTrackTemp=25.1)
    base.update(kw)
    return _fill(Rf2ScoringInfo(), base)


def car(car_id: int, place: int, **kw: Any) -> Rf2VehicleScoring:
    base = dict(mID=car_id, mPlace=place, mDriverName=f"Driver {car_id}", mTotalLaps=1, mSector=1,
                mLapDist=1000.0, mLastLapTime=110.0 + place, mBestLapTime=110.0 + place,
                mTimeBehindLeader=(place - 1) * 1.5, mTimeBehindNext=1.5 if place > 1 else 0.0,
                mCountLapFlag=2, mLapStartET=60.0)
    base.update(kw)
    return _fill(Rf2VehicleScoring(), base)


def tel(car_id: int, **kw: Any) -> Rf2VehicleTelemetry:
    t = _fill(Rf2VehicleTelemetry(), dict(mID=car_id, mGear=4, mEngineRPM=6339.0, mFuel=18.8,
                                          mFuelCapacity=26.5, mRearBrakeBias=0.44,
                                          mFrontTireCompoundName="Slicks Road", mLocalVel=[0.0, 0.0, -50.0]))
    for w in t.mWheels:
        _fill(w, dict(mWear=0.98, mTemperature=[K + 60.0, K + 62.0, K + 64.0], mTireCarcassTemperature=K + 70.0,
                      mPressure=138.0, mBrakeTemp=K + 300.0))
    return _fill(t, kw)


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


# ------------------------------------------------------------------------------ structs


def test_struct_sizes_and_layouts() -> None:
    assert [ctypes.sizeof(s) for s in (Rf2Wheel, Rf2VehicleTelemetry, Rf2ScoringInfo, Rf2VehicleScoring)] == [
        260, 1888, 548, 584]
    assert Rf2VehicleTelemetry.mWheels.offset == 848 and Rf2VehicleScoring.mPitState.offset == 457
    assert RF2_PLUGIN_LAYOUT.scoring_size == 75312 and RF2_PLUGIN_LAYOUT.telemetry_size == 241680
    assert LMU_BUILTIN_LAYOUT.scoring_size == 324824


@pytest.mark.parametrize(("raw", "expected"), [(0, SessionType.PRACTICE), (3, SessionType.PRACTICE),
                                               (6, SessionType.QUALIFYING), (9, SessionType.PRACTICE),
                                               (10, SessionType.RACE), (13, SessionType.RACE),
                                               (99, SessionType.UNKNOWN)])
def test_session_types(raw: int, expected: SessionType) -> None:
    assert session_type_for(raw) == expected


# ------------------------------------------------------------------------------ rF2 decoder


def test_rf2_player_joined_by_id_and_units_converted() -> None:
    # Telemetry is in a different order from scoring, and the player is not first in either.
    vehicles = [car(4, 1), car(0, 3, mIsPlayer=True, mSector=0, mCurSector1=58.357, mCurSector2=86.561,
                                 mLapStartET=40.0), car(1, 2)]
    telems = [tel(1, mFuel=1.0), tel(0), tel(4, mFuel=2.0)]
    f = decode_rf2(info(), vehicles, telems)
    own = f.own_car
    assert (own.position, own.current_lap, own.sector) == (3, 2, 3)  # mSector 0 is sector 3
    assert (own.sector1_time_ms, own.sector2_time_ms) == (58357, 28204)
    assert own.current_lap_time_ms == 60000 and own.last_lap_time_ms == 113000
    assert (own.speed_kph, own.gear, own.rpm, own.brake_bias_pct) == (180.0, 4, 6339, 56.0)
    assert f.fuel.fuel_in_tank_kg == round(18.8 * 0.75, 3) and f.fuel.fuel_capacity_kg == round(26.5 * 0.75, 3)
    fl = f.tyres.fl
    assert (fl.wear_pct, fl.surface_temp_c, fl.inner_temp_c, fl.brake_temp_c) == (2.0, 62.0, 70.0, 300.0)
    assert fl.pressure_psi == round(138.0 * 0.1450377, 2) and f.tyres.compound == "Slicks Road"
    assert f.session.session_type == SessionType.RACE and f.session.total_laps == 5
    assert f.session.track_name == "Zandvoort 2021" and f.session.track_length_m == 4245.6


def test_rf2_garage_temperatures_are_unavailable() -> None:
    cold = tel(0)
    for w in cold.mWheels:
        _fill(w, dict(mTemperature=[0.0, 0.0, 0.0], mTireCarcassTemperature=0.0, mBrakeTemp=0.0))
    f = decode_rf2(info(), [car(0, 1, mIsPlayer=True)], [cold])
    assert f.tyres.fl.surface_temp_c is None and f.tyres.fl.brake_temp_c is None


def test_rf2_lap_validity_live_and_at_the_line() -> None:
    decoder = RF2_SPEC.build_decoder()
    f = decode_rf2(info(), [car(0, 1, mIsPlayer=True, mCountLapFlag=1)], [tel(0)], decoder, seq=1)
    assert f.own_car.current_lap_invalid is True
    # The flag recovers mid-lap (seen in both games): the live verdict follows it.
    f = decode_rf2(info(), [car(0, 1, mIsPlayer=True, mCountLapFlag=2)], [tel(0)], decoder, seq=3)
    assert f.own_car.current_lap_invalid is False
    f = decode_rf2(info(), [car(0, 1, mIsPlayer=True, mTotalLaps=2, mLastLapTime=-1.0)], [tel(0)], decoder, seq=5)
    assert f.own_car.last_lap_invalid is True and f.own_car.last_lap_time_ms is None


@pytest.mark.parametrize(
    ("si", "player", "flag", "sc", "sectors"),
    [
        (dict(), dict(), FlagType.GREEN, SafetyCarStatus.NONE, [FlagType.GREEN] * 3),
        (dict(mSectorFlag=[1, 11, 11]), dict(), FlagType.YELLOW, SafetyCarStatus.NONE,
         [FlagType.YELLOW, FlagType.GREEN, FlagType.GREEN]),
        (dict(mSectorFlag=[3, 11, 11]), dict(), FlagType.GREEN, SafetyCarStatus.NONE, [FlagType.GREEN] * 3),
        (dict(mGamePhase=6), dict(), FlagType.YELLOW, SafetyCarStatus.FULL, [FlagType.GREEN] * 3),
        (dict(mYellowFlagState=2), dict(), FlagType.YELLOW, SafetyCarStatus.FULL, [FlagType.GREEN] * 3),
        (dict(), dict(mFlag=6), FlagType.BLUE, SafetyCarStatus.NONE, [FlagType.GREEN] * 3),
        (dict(mGamePhase=3), dict(), FlagType.NONE, SafetyCarStatus.FORMATION, [FlagType.NONE] * 3),
        (dict(mGamePhase=7), dict(), FlagType.RED, SafetyCarStatus.NONE, [FlagType.NONE] * 3),
        (dict(mGamePhase=8, mSectorFlag=[2, 2, 2]), dict(), FlagType.CHEQUERED, SafetyCarStatus.NONE,
         [FlagType.NONE] * 3),
        (dict(mGamePhase=8, mSession=6), dict(), FlagType.NONE, SafetyCarStatus.NONE, [FlagType.NONE] * 3),
    ],
)
def test_rf2_flags(si: dict, player: dict, flag: FlagType, sc: SafetyCarStatus, sectors: list) -> None:
    f = decode_rf2(info(**si), [car(0, 1, mIsPlayer=True, **player)], [tel(0)])
    assert (f.flags.flag, f.flags.safety_car, list(f.flags.sector_flags)) == (flag, sc, sectors)


def test_rf2_standings_use_native_gaps_and_per_car_compounds() -> None:
    vehicles = [car(7, 3, mInPits=True, mNumPitstops=1), car(0, 2, mIsPlayer=True), car(4, 1), car(9, 0)]
    telems = [tel(4, mFrontTireCompoundName="Wet"), tel(0), tel(7)]
    f = decode_rf2(info(), vehicles, telems)
    st = f.standings
    assert st.player_car_index == 0
    assert [e.car_index for e in st.entries] == [4, 0, 7]  # ordered, unclassified car dropped
    leader, second, third = st.entries
    assert (leader.gap_to_leader_s, leader.gap_to_car_ahead_s, leader.tyre_compound) == (0.0, None, "Wet")
    assert (second.gap_to_leader_s, second.gap_to_car_ahead_s) == (1.5, 1.5)
    assert (third.in_pits, third.pit_stops, third.current_lap) == (True, 1, 2)


def test_rf2_pit_states_and_penalties_in_extras() -> None:
    for state, name in [(2, "entering"), (3, "stopped"), (4, "exiting")]:
        f = decode_rf2(info(), [car(0, 1, mIsPlayer=True, mPitState=state, mNumPenalties=1)], [tel(0)])
        assert (f.extras["pit_state"], f.extras["penalties"]) == (name, 1)


def test_rf2_restart_starts_a_new_session() -> None:
    decoder = RF2_SPEC.build_decoder()
    first = decode_rf2(info(mCurrentET=300.0), [car(0, 1, mIsPlayer=True)], [tel(0)], decoder, ts=10.0, seq=1)
    again = decode_rf2(info(mCurrentET=301.0), [car(0, 1, mIsPlayer=True)], [tel(0)], decoder, ts=11.0, seq=3)
    restart = decode_rf2(info(mCurrentET=0.5, mGamePhase=0), [car(0, 1, mIsPlayer=True)], [tel(0)], decoder,
                         ts=12.0, seq=5)
    assert first.session.session_uid == again.session.session_uid != restart.session.session_uid


def test_rf2_without_session_or_player_decodes_nothing_for_own_car() -> None:
    f = decode_rf2(info(mTrackName="", mNumVehicles=0), [], [])
    assert f.own_car is None and f.standings is None


def test_rf2_capabilities() -> None:
    caps = RF2_SPEC.build_decoder().capabilities()
    for native in ("standings.entries", "flags.sector_flags", "own_car.current_lap_invalid", "tyres.fl.wear_pct"):
        assert caps[native] == Provenance.NATIVE
    for missing in ("fuel.virtual_energy_pct", "own_car.tc_level", "tyres.fl.brake_pad_mm"):
        assert caps[missing] == Provenance.UNAVAILABLE


# ------------------------------------------------------------------------------ LMU decoder


def _lmu_cars() -> tuple[list[Any], list[Any]]:
    vehicles = [car(5, 1, mDriverName="Nicky Catsburg"), car(0, 2, mIsPlayer=True, mPitState=4)]
    telems = [tel(5), tel(0, mVirtualEnergy=0.966, mSoC=0.5, mTC=6, mTCMax=11, mABS=0, mABSMax=0,
                           mMotorMap=1, mMotorMapMax=1, mTrackLimitsSteps=11, mFrontTireCompoundName="Medium")]
    return vehicles, telems


def test_lmu_builtin_single_block() -> None:
    vehicles, telems = _lmu_cars()
    data = lmu_block(info(mTrackName="Bahrain Outer Circuit", mSessionTimeRemaining=61.7,
                          mTrackLimitsStepsPerPoint=4, mTrackLimitsStepsPerPenalty=20), vehicles, telems,
                     player_idx=1)
    f = LMU_SPEC.build_decoder().decode(RawSnapshot(timestamp_s=1.0, slots={"data": RawSlot("data", data, 1.0, 1)}))
    assert f.session.game_id == "lmu" and f.session.session_time_left_s == 61.7
    assert f.fuel.virtual_energy_pct == 96.6
    assert (f.own_car.tc_level, f.own_car.abs_level, f.own_car.engine_map) == (6, None, "1/1")
    assert f.tyres.compound == "Medium"
    assert f.extras["pit_state"] == "stopped"  # LMU uses 4 for stopped
    assert (f.extras["track_limits_points"], f.extras["track_limits_steps_per_penalty"]) == (2.75, 20)
    assert [e.driver_name for e in f.standings.entries] == ["Nicky Catsburg", "Driver 0"]


def test_lmu_player_telemetry_from_player_index() -> None:
    """LMU tells us the player's telemetry slot; it wins over joining by id."""
    vehicles = [car(0, 1, mIsPlayer=True)]
    telems = [tel(3, mFuel=5.0), tel(0, mFuel=40.0)]
    data = lmu_block(info(), vehicles, telems, player_idx=0)  # slot 0 holds car 3
    f = LMU_SPEC.build_decoder().decode(RawSnapshot(timestamp_s=1.0, slots={"data": RawSlot("data", data, 1.0, 1)}))
    assert f.fuel.fuel_in_tank_kg == round(5.0 * 0.75, 3)


def test_lmu_decoder_reads_the_rf2_plugin_blocks_too() -> None:
    vehicles, telems = _lmu_cars()
    f = LMU_PLUGIN_SPEC.build_decoder().decode(rf2_snapshot(*rf2_blocks(info(), vehicles, telems), 1.0, 1))
    assert f.session.game_id == "lmu" and f.fuel.virtual_energy_pct == 96.6


def test_lmu_block_specs_per_source() -> None:
    (builtin,) = LMU_SPEC.block_specs().values()
    assert (builtin.name, builtin.counter_offset, builtin.guard_name, builtin.reopen_when_unchanged) == (
        "LMU_Data", None, "LMU_SharedMemoryLockData", True)
    plugin = LMU_PLUGIN_SPEC.block_specs()
    assert set(plugin) == {"scoring", "telemetry"} and all(s.version_block for s in plugin.values())
    with pytest.raises(ValueError):
        LmuSpec(source="nope")


def test_lmu_config_source(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("sampler:\n  game_id: lmu\n  lmu:\n    source: rf2_plugin\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.sampler.lmu.source == "rf2_plugin"
    buffer = default_registry().get("lmu").build_live_buffer(cfg.sampler)
    assert set(buffer.blocks) == {"scoring", "telemetry"}
    cfg_path.write_text("sampler:\n  lmu:\n    source: udp\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sampler.lmu.source"):
        load_config(cfg_path)


# ------------------------------------------------------------------------------ end to end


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


def test_rf2_replay_through_sampler_and_tools(tmp_path: Path) -> None:
    rec = tmp_path / "rf2.rec"
    _write_rf2_race(rec)
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    try:
        buf = ReplayBuffer(rec, speed=0.0)
        Sampler(buffer=buf, decoder=default_registry().get("rf2").build_decoder(), conn=conn,
                clock=lambda: buf.last_timestamp_s).run_replay()
        end = buf.last_timestamp_s
        sessions = conn.execute("SELECT game_id, track, session_type FROM sessions").fetchall()
        assert [tuple(r) for r in sessions] == [("rf2", "Zandvoort 2021", "race")]
        laps = conn.execute("SELECT lap_number, lap_time_ms FROM laps ORDER BY lap_number").fetchall()
        assert [tuple(r) for r in laps] == [(1, 100000), (2, 90000)]
        types = [r[0] for r in conn.execute("SELECT type FROM events ORDER BY id")]
        for expected in ("yellow_flag", "pit_entry", "pit_exit", "lap_completed"):
            assert expected in types, (expected, types)
        with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
            board = h.call("get_leaderboard", {})
            assert board.available, board.reason
            fuel = h.call("get_fuel_status", {})
            assert fuel.available and fuel.data["fuel_in_tank_kg"] > 0
    finally:
        conn.close()
