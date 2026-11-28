"""Phase 5 step 3: Automobilista 2 decoder with synthetic blocks (no recordings needed)."""

from __future__ import annotations

import ctypes
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from racing.app.harness import LocalHarness
from racing.common.canonical import FlagType, Provenance, SafetyCarStatus, SessionType
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.decoders.maps.ams2 import AMS2_SPEC
from racing.sampler.decoders.maps.ams2_structs import (
    SEQUENCE_OFFSET,
    SHARED_MEMORY_SIZE,
    Ams2Participant,
    Ams2SharedMemory,
)
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

K = 273.15
LAYOUT = Path(__file__).resolve().parents[1] / "data" / "layouts" / "ams2_headers.json"


def _set(obj: Any, values: dict[str, Any]) -> Any:
    for name, value in values.items():
        if isinstance(value, str):
            value = value.encode("utf-8")
        if isinstance(value, (list, tuple)):
            arr = getattr(obj, name)
            for i, v in enumerate(value):
                arr[i] = v.encode("utf-8") if isinstance(v, str) else v
        else:
            setattr(obj, name, value)
    return obj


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
    _set(sm, base)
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
        _set(p, dict(mIsActive=True, mName=f"Driver {i}", mRacePosition=i + 1, mLapsCompleted=2,
                     mCurrentLap=3, mCurrentSector=0, mCurrentLapDistance=1000.0))
        _set(p, {k: v for k, v in c.items() if hasattr(Ams2Participant, k)})
        sm.mLastLapTimes[i] = c.get("last", 90.0 + i)
        sm.mFastestLapTimes[i] = c.get("best", 89.0 + i)
        sm.mPitModes[i] = c.get("pit", 0)
        sm.mLapsInvalidated[i] = c.get("invalid", False)
    return bytes(sm)


def decode(data: bytes, decoder: Any = None, ts: float = 1.0, seq: int = 1) -> Any:
    decoder = decoder or AMS2_SPEC.build_decoder()
    return decoder.decode(RawSnapshot(timestamp_s=ts, slots={"data": RawSlot("data", data, ts, seq)}))


# ------------------------------------------------------------------------------ layout


def test_struct_layout() -> None:
    assert ctypes.sizeof(Ams2SharedMemory) == SHARED_MEMORY_SIZE == 20700
    assert Ams2SharedMemory.mSequenceNumber.offset == SEQUENCE_OFFSET == 7320
    assert Ams2SharedMemory.mParticipantInfo.offset == 28 and ctypes.sizeof(Ams2Participant) == 100
    assert Ams2SharedMemory.mYellowFlagState.offset == 20688


def test_struct_offsets_match_header_layout() -> None:
    if not LAYOUT.exists():
        pytest.skip(f"{LAYOUT} not present (racing-layout-check headers --game ams2 --header SharedMemory.h)")
    records = json.loads(LAYOUT.read_text(encoding="utf-8"))["records"]
    for struct_type, name in ((Ams2SharedMemory, "SharedMemory"), (Ams2Participant, "ParticipantInfo")):
        fields = {f["name"]: f for f in records[name]["fields"]}
        assert records[name]["size"] == ctypes.sizeof(struct_type)
        for fname, ctype in struct_type._fields_:
            if fname.startswith("_pad_"):
                continue
            assert (fields[fname]["offset"], fields[fname]["size"]) == (
                getattr(struct_type, fname).offset, ctypes.sizeof(ctype)), fname


def test_block_spec_uses_the_seqlock() -> None:
    (spec,) = AMS2_SPEC.block_specs().values()
    assert (spec.name, spec.size, spec.counter_offset, spec.seqlock) == ("$pcars2$", 20700, 7320, True)


# ------------------------------------------------------------------------------ decoding


def test_units_and_fields() -> None:
    f = decode(block([dict(mCurrentSector=1, mRacePosition=3)], mCurrentTime=41.5, mLastLapTime=90.0,
                     mBestLapTime=89.5, mCurrentSector1Time=28.1, mTractionControlSetting=3, mCarFlags=8))
    assert f.session.game_id == "ams2" and f.session.session_type == SessionType.RACE
    assert (f.session.track_name, f.session.total_laps, f.session.track_length_m) == ("Interlagos GP", 10, 4309.0)
    own = f.own_car
    assert (own.position, own.current_lap, own.sector, own.current_lap_time_ms) == (3, 3, 2, 41500)
    assert (own.last_lap_time_ms, own.best_lap_time_ms, own.sector1_time_ms, own.sector2_time_ms) == (
        90000, 89500, 28100, None)
    assert (own.speed_kph, own.gear, own.rpm, own.brake_bias_pct, own.tc_level, own.abs_level) == (
        180.0, 5, 9000, 56.0, 3, None)
    assert own.pit_limiter is True and own.in_pits is False
    assert f.fuel.fuel_in_tank_kg == 37.5 and f.fuel.fuel_capacity_kg == 75.0  # 50 L of 100 L
    fl = f.tyres.fl
    assert (fl.wear_pct, fl.surface_temp_c, fl.inner_temp_c, fl.pressure_psi, fl.brake_temp_c) == (
        2.0, 82.0, 90.0, 26.5, 400.0)
    assert f.tyres.compound == "Slick Medium"
    assert (f.weather.air_temp_c, f.weather.track_temp_c) == (24.0, 31.0)


def test_timed_session_reports_time_left_not_laps() -> None:
    f = decode(block(mSessionDuration=1200.0, mEventTimeRemaining=754.3))
    assert f.session.session_time_left_s == 754.3 and f.session.total_laps is None


def test_other_versions_are_not_decoded(caplog: pytest.LogCaptureFixture) -> None:
    decoder = AMS2_SPEC.build_decoder()
    with caplog.at_level(logging.ERROR, logger="racing.sampler.ams2"):
        f = decode(block(mVersion=13), decoder)
        decode(block(mVersion=13), decoder, seq=2)
    assert f.own_car is None and f.session is None
    assert sum("version 13" in r.message for r in caplog.records) == 1


@pytest.mark.parametrize("game_state", [0, 1, 6, 7])
def test_menus_and_replays_are_ignored(game_state: int) -> None:
    f = decode(block(mGameState=game_state))
    assert f.own_car is None


def test_quitting_to_the_menus_does_not_start_new_sessions() -> None:
    # Seen live: paused, then session state flickers 5 -> 0 -> 5 -> 0 while leaving the race.
    decoder = AMS2_SPEC.build_decoder()
    uids = set()
    for i, ss in enumerate([5, 5, 0, 5, 0, 5, 0]):
        f = decode(block(mGameState=3, mSessionState=ss), decoder, ts=float(i), seq=i + 1)
        if f.session is not None:
            uids.add(f.session.session_uid)
        else:
            assert ss == 0
    assert len(uids) == 1


@pytest.mark.parametrize(
    ("kw", "flag", "sc"),
    [
        (dict(mHighestFlagColour=1), FlagType.GREEN, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=2), FlagType.BLUE, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=3), FlagType.NONE, SafetyCarStatus.NONE),  # slow car ahead
        (dict(mHighestFlagColour=4), FlagType.WHITE, SafetyCarStatus.NONE),  # final lap
        (dict(mHighestFlagColour=6), FlagType.YELLOW, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=7), FlagType.DOUBLE_YELLOW, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=8), FlagType.PENALTY, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=9), FlagType.ORANGE, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=10), FlagType.BLACK, SafetyCarStatus.NONE),
        (dict(mHighestFlagColour=11), FlagType.CHEQUERED, SafetyCarStatus.NONE),
        (dict(mYellowFlagState=2), FlagType.YELLOW, SafetyCarStatus.FULL),
        (dict(mYellowFlagState=8), FlagType.RED, SafetyCarStatus.NONE),
        (dict(mSessionState=4, mHighestFlagColour=0), FlagType.NONE, SafetyCarStatus.FORMATION),
    ],
)
def test_flags(kw: dict, flag: FlagType, sc: SafetyCarStatus) -> None:
    f = decode(block(**kw))
    assert (f.flags.flag, f.flags.safety_car) == (flag, sc)


def test_standings_order_names_and_progress_gaps() -> None:
    decoder = AMS2_SPEC.build_decoder()
    cars = lambda d0, d1: [dict(mRacePosition=2, mCurrentLapDistance=d0), dict(mRacePosition=1, mCurrentLapDistance=d1)]
    for i in range(30):  # both cars at 50 m/s, the leader 100 m (2 s) ahead
        f = decode(block(cars(1000.0 + 50.0 * i, 1100.0 + 50.0 * i)), decoder, ts=float(i), seq=i + 1)
    st = f.standings
    assert st.player_car_index == 0
    assert [e.car_index for e in st.entries] == [1, 0]
    assert st.entries[0].driver_name == "Driver 1" and st.entries[0].gap_to_leader_s == 0.0
    assert st.entries[1].gap_to_car_ahead_s == pytest.approx(2.0, abs=0.1)


def test_lap_validity_latches_until_the_line() -> None:
    decoder = AMS2_SPEC.build_decoder()
    f = decode(block([dict(mLapsCompleted=2)], mLapInvalidated=True), decoder, seq=1)
    assert f.own_car.current_lap_invalid is True
    f = decode(block([dict(mLapsCompleted=3)], mLapInvalidated=False, mLastLapTime=95.0), decoder, seq=2)
    assert (f.own_car.current_lap_invalid, f.own_car.last_lap_invalid) == (False, True)


def test_restart_and_formation_lap_session_ids() -> None:
    decoder = AMS2_SPEC.build_decoder()
    formation = decode(block(mSessionState=4), decoder, ts=1.0, seq=1)
    race = decode(block(mSessionState=5), decoder, ts=2.0, seq=2)
    assert formation.session.session_uid == race.session.session_uid  # formation belongs to the race
    decode(block(mGameState=5), decoder, ts=3.0, seq=3)  # restarting: not decoded
    again = decode(block([dict(mLapsCompleted=0)]), decoder, ts=4.0, seq=4)
    assert again.session.session_uid != race.session.session_uid


# ------------------------------------------------------------------------------ penalties


def _events(frames: list[dict]) -> list:
    decoder = AMS2_SPEC.build_decoder()
    out = []
    for i, kw in enumerate(frames):
        out.extend(decode(block(**kw), decoder, ts=float(i), seq=i + 1).native_events)
    return out


def test_drive_through_issued_and_served_in_the_pit_lane() -> None:
    events = _events([dict(mPitSchedule=0), dict(mPitSchedule=5), dict(mPitSchedule=5, mPitMode=1),
                      dict(mPitSchedule=0, mPitMode=3)])
    assert [e.code for e in events] == ["PENA", "DTSV"]
    assert (events[0].payload["penalty"], events[0].payload["summary"]) == ("drive_through", "Drive-through penalty")


def test_stop_go_served_and_cleared_elsewhere_is_silent() -> None:
    served = _events([dict(), dict(mPitSchedule=6), dict(mPitSchedule=6, mPitMode=2), dict(mPitSchedule=0, mPitMode=2)])
    assert [e.code for e in served] == ["PENA", "SGSV"]
    cleared = _events([dict(), dict(mPitSchedule=6), dict(mPitSchedule=0)])  # not in the pit lane
    assert [e.code for e in cleared] == ["PENA"]


def test_warnings_drive_through_and_disqualification() -> None:
    # The sequence seen live with track-limit tolerance 1: warning, warning + drive-through,
    # warning, then a disqualification that clears the drive-through on track (not served).
    events = _events([
        dict(),
        dict(mHighestFlagColour=8),
        dict(mHighestFlagColour=0),
        dict(mHighestFlagColour=8, mPitSchedule=5),
        dict(mHighestFlagColour=0, mPitSchedule=5),
        dict(mHighestFlagColour=8, mPitSchedule=5),
        dict(mHighestFlagColour=0, mPitSchedule=5),
        dict(mHighestFlagColour=10, mRaceState=4, mPitSchedule=0),
        dict(mHighestFlagColour=10, mRaceState=4, mPitSchedule=0),
    ])
    assert [e.code for e in events] == ["PENA"] * 4
    kinds = [(e.payload["penalty"], e.payload["category"], e.payload["warnings_this_session"]) for e in events]
    assert kinds == [
        ("warning", "warning", 1),
        ("drive_through", "penalty", 2),
        ("warning", "warning", 3),
        ("disqualified", "disqualification", 3),
    ]
    assert events[1].payload["summary"] == "Drive-through penalty after repeated warnings"


def test_capabilities() -> None:
    caps = AMS2_SPEC.build_decoder().capabilities()
    for native in ("standings.entries", "flags.safety_car", "own_car.current_lap_invalid", "tyres.fl.wear_pct"):
        assert caps[native] == Provenance.NATIVE
    for missing in ("flags.sector_flags", "fuel.virtual_energy_pct", "tyres.fl.brake_pad_mm"):
        assert caps[missing] == Provenance.UNAVAILABLE


# ------------------------------------------------------------------------------ end to end


def _write_race(path: Path, timed: bool = False) -> None:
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


def test_ams2_replay_through_sampler_and_tools(tmp_path: Path) -> None:
    rec = tmp_path / "ams2.rec"
    _write_race(rec)
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    try:
        buf = ReplayBuffer(rec, speed=0.0)
        Sampler(buffer=buf, decoder=default_registry().get("ams2").build_decoder(), conn=conn,
                clock=lambda: buf.last_timestamp_s).run_replay()
        sessions = conn.execute("SELECT game_id, track, session_type FROM sessions").fetchall()
        assert [tuple(r) for r in sessions] == [("ams2", "Interlagos GP", "race")]
        laps = conn.execute("SELECT lap_number, lap_time_ms FROM laps ORDER BY lap_number").fetchall()
        assert [tuple(r) for r in laps] == [(1, 100000), (2, 100000)]
        events = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT type, payload FROM events ORDER BY id")]
        types = [t for t, _ in events]
        for expected in ("yellow_flag", "pit_entry", "pit_exit", "penalty_issued", "penalty_served"):
            assert expected in types, (expected, types)
        assert next(p for t, p in events if t == "penalty_served")["penalty"] == "drive_through"
        with LocalHarness.from_db(conn, clock=lambda: buf.last_timestamp_s, stale_threshold_s=1e9) as h:
            board = h.call("get_leaderboard", {})
            assert board.available, board.reason
            assert h.call("get_fuel_status", {}).available
    finally:
        conn.close()


def test_ams2_timed_race_counts_the_additional_lap(tmp_path: Path) -> None:
    rec = tmp_path / "ams2_timed.rec"
    _write_race(rec, timed=True)
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    try:
        buf = ReplayBuffer(rec, speed=0.0)
        Sampler(buffer=buf, decoder=default_registry().get("ams2").build_decoder(), conn=conn,
                clock=lambda: buf.last_timestamp_s).run_replay()
        with LocalHarness.from_db(conn, clock=lambda: buf.last_timestamp_s, stale_threshold_s=1e9) as h:
            fuel = h.call("get_fuel_status", {})
            assert fuel.available, fuel.reason
            assert fuel.data["race_laps_remaining_source"] == "timed_estimate"
            # 301 s left at 100 s laps: finish this lap, 3 more started before zero, plus 1 extra.
            assert fuel.data["race_laps_remaining"] == pytest.approx(4.01, abs=0.02)
    finally:
        conn.close()
