"""Phase 5 step 2: rFactor 2 and Le Mans Ultimate decoders with synthetic blocks.

Values follow the live probes (rF2 at Zandvoort, LMU at Bahrain); recordings are not
committed, so blocks are built from the sparse structs here.
"""

from __future__ import annotations

import ctypes
from pathlib import Path

import pytest

from racing.app.harness import LocalHarness
from racing.common.canonical import FlagType, Provenance, SafetyCarStatus, SessionType
from racing.common.config import load_config
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.buffers.shm_consistency import ContentCompare, VersionBlock, WriteGuard
from racing.sampler.games.rf2.lmu import LMU_PLUGIN_SPEC, LMU_SPEC, LmuSpec
from racing.sampler.games.rf2.rf2 import RF2_SPEC, session_type_for
from racing.sampler.games.rf2.structs import (
    LMU_BUILTIN_LAYOUT,
    RF2_PLUGIN_LAYOUT,
    Rf2ScoringInfo,
    Rf2VehicleScoring,
    Rf2VehicleTelemetry,
    Rf2Wheel,
)
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support.rf2 import (
    car,
    decode_rf2,
    info,
    lmu_block,
    lmu_cars,
    rf2_blocks,
    rf2_snapshot,
    tel,
    write_rf2_race,
)
from tests.support.structs import fill_struct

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
        fill_struct(w, dict(mTemperature=[0.0, 0.0, 0.0], mTireCarcassTemperature=0.0, mBrakeTemp=0.0))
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


@pytest.mark.parametrize(("yfs", "ending"), [(0, False), (2, False), (4, False), (5, True), (6, True), (7, False)])
def test_rf2_safety_car_ending_on_the_last_caution_lap_and_resume(yfs: int, ending: bool) -> None:
    f = decode_rf2(info(mYellowFlagState=yfs), [car(0, 1, mIsPlayer=True)], [tel(0)])
    assert f.flags.safety_car_ending is ending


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




def test_lmu_builtin_single_block() -> None:
    vehicles, telems = lmu_cars()
    data = lmu_block(info(mTrackName="Bahrain Outer Circuit", mSessionTimeRemaining=61.7,
                          mTrackLimitsStepsPerPoint=4, mTrackLimitsStepsPerPenalty=20), vehicles, telems,
                     player_idx=1)
    f = LMU_SPEC.build_decoder().decode(RawSnapshot(timestamp_s=1.0, slots={"data": RawSlot("data", data, 1.0, 1)}))
    assert f.session.game_id == "lmu" and f.session.session_time_left_s == 61.7
    assert f.fuel.virtual_energy_pct == 96.6
    assert (f.own_car.tc_level, f.own_car.abs_level, f.own_car.engine_map) == (6, None, "1/1")
    assert f.tyres.compound == "Medium"
    assert [e.driver_name for e in f.standings.entries] == ["Nicky Catsburg", "Driver 0"]


def test_lmu_player_telemetry_from_player_index() -> None:
    """LMU tells us the player's telemetry slot; it wins over joining by id."""
    vehicles = [car(0, 1, mIsPlayer=True)]
    telems = [tel(3, mFuel=5.0), tel(0, mFuel=40.0)]
    data = lmu_block(info(), vehicles, telems, player_idx=0)  # slot 0 holds car 3
    f = LMU_SPEC.build_decoder().decode(RawSnapshot(timestamp_s=1.0, slots={"data": RawSlot("data", data, 1.0, 1)}))
    assert f.fuel.fuel_in_tank_kg == round(5.0 * 0.75, 3)


def test_lmu_decoder_reads_the_rf2_plugin_blocks_too() -> None:
    vehicles, telems = lmu_cars()
    f = LMU_PLUGIN_SPEC.build_decoder().decode(rf2_snapshot(*rf2_blocks(info(), vehicles, telems), 1.0, 1))
    assert f.session.game_id == "lmu" and f.fuel.virtual_energy_pct == 96.6


def test_lmu_block_specs_per_source() -> None:
    (builtin,) = LMU_SPEC.block_specs().values()
    assert (builtin.name, builtin.consistency, builtin.guard) == (
        "LMU_Data", ContentCompare(reopen_on_stall=True), WriteGuard("LMU_SharedMemoryLockData"))
    plugin = LMU_PLUGIN_SPEC.block_specs()
    assert set(plugin) == {"scoring", "telemetry"}
    assert all(s.consistency == VersionBlock() for s in plugin.values())
    with pytest.raises(ValueError):
        LmuSpec(source="nope")


def test_lmu_config_source(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("sampler:\n  game_id: lmu\n  games:\n    lmu:\n      source: rf2_plugin\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.sampler.games.lmu.source == "rf2_plugin"
    buffer = default_registry().get("lmu").build_live_buffer(cfg.sampler)
    assert set(buffer.blocks) == {"scoring", "telemetry"}
    cfg_path.write_text("sampler:\n  games:\n    lmu:\n      source: udp\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sampler.games.lmu.source"):
        load_config(cfg_path)


# ------------------------------------------------------------------------------ end to end




def test_rf2_replay_through_sampler_and_tools(tmp_path: Path) -> None:
    rec = tmp_path / "rf2.rec"
    write_rf2_race(rec)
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


# ------------------------------------------------------------------------------ damage


def _dented(**kw: object) -> object:
    return tel(0, mDentSeverity=[0, 1, 0, 0, 2, 0, 0, 0], **kw)


def test_rf2_damage_from_dents_detached_parts_and_overheating() -> None:
    own = decode_rf2(info(), [car(0, 1, mIsPlayer=True)], [_dented(mOverheating=True)]).own_car
    assert (own.aero_damage_pct, own.part_detached, own.engine_overheating) == (100.0, False, True)
    some = decode_rf2(info(), [car(0, 1, mIsPlayer=True)], [tel(0, mDentSeverity=[1] * 8, mDetached=True)]).own_car
    assert (some.aero_damage_pct, some.part_detached, some.engine_overheating) == (50.0, True, False)


def test_rf2_a_lost_wheel_is_a_detached_part() -> None:
    t = tel(0)
    t.mWheels[2].mDetached = True
    assert decode_rf2(info(), [car(0, 1, mIsPlayer=True)], [t]).own_car.part_detached is True


def test_rf2_engine_and_suspension_damage_are_unavailable() -> None:
    caps = RF2_SPEC.build_decoder().capabilities()
    assert caps["own_car.aero_damage_pct"] == Provenance.NATIVE
    assert caps["own_car.engine_damage_pct"] == caps["own_car.suspension_damage_pct"] == Provenance.UNAVAILABLE


@pytest.mark.parametrize("spec", [LMU_SPEC, LMU_PLUGIN_SPEC], ids=["builtin", "rf2_plugin"])
def test_lmu_damage_from_either_source(spec: LmuSpec) -> None:
    vehicles, telems = [car(0, 1, mIsPlayer=True)], [_dented(mDetached=True)]
    if spec.source == "builtin":
        data = lmu_block(info(), vehicles, telems, player_idx=0)
        raw = RawSnapshot(timestamp_s=1.0, slots={"data": RawSlot("data", data, 1.0, 1)})
    else:
        raw = rf2_snapshot(*rf2_blocks(info(), vehicles, telems), 1.0, 1)
    own = spec.build_decoder().decode(raw).own_car
    assert (own.aero_damage_pct, own.part_detached) == (100.0, True)


def _wheels(t, *index_type: tuple[int, int]):
    for w, (idx, kind) in zip(t.mWheels, index_type, strict=True):
        w.mCompoundIndex, w.mCompoundType = idx, kind
    return t


def test_lmu_per_wheel_compounds_from_a_recorded_mixed_set() -> None:
    from racing.sampler.games.rf2.rf2 import tyre_compounds

    # Recorded in LMU: FL Soft, FR Medium, RL Hard, RR Wet; the name fields name the front and
    # rear index fields' compounds (the rear pair moved from RL to RR during the lap).
    t = _wheels(tel(0, mFrontTireCompoundName="Soft", mFrontTireCompoundIndex=0,
                    mRearTireCompoundName="Hard", mRearTireCompoundIndex=2), (0, 0), (1, 1), (2, 2), (3, 3))
    assert tyre_compounds(t, per_wheel=True) == ("Soft", "Medium", "Hard", "Wet")
    t.mRearTireCompoundName, t.mRearTireCompoundIndex = b"Wet", 3
    assert tyre_compounds(t, per_wheel=True) == ("Soft", "Medium", "Hard", "Wet")
    # The rF2 plugin does not fill the wheel fields: per axle from the names.
    assert tyre_compounds(t, per_wheel=False) == ("Soft", "Soft", "Wet", "Wet")


def test_rf2_compound_per_axle() -> None:
    f = decode_rf2(info(), [car(0, 1, mIsPlayer=True)],
                   [tel(0, mFrontTireCompoundName="Soft", mRearTireCompoundName="Medium")])
    assert (f.tyres.compound, f.tyres.fl.compound, f.tyres.rr.compound) == ("Soft/Medium", "Soft", "Medium")
