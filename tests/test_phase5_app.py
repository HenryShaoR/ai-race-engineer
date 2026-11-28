"""Phase 5 step 4: rF2/LMU penalties, game rules, virtual energy and timed-race fuel maths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from racing.app.harness import LocalHarness
from racing.app.harness.repositories.base import SampleRecord
from racing.app.harness.services.fuel import _derive_energy_per_lap, _timed_laps_remaining
from racing.common.canonical import FuelState, OwnCarState
from racing.common.db import apply_migrations, connect_db
from racing.common.games import get_game_prompt, rules_for
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.decoders.maps.lmu import LMU_SPEC
from racing.sampler.decoders.maps.rf2 import RF2_SPEC
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from test_phase5_rf2 import car, info, lmu_block, rf2_blocks, rf2_snapshot, tel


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


# ------------------------------------------------------------------------------ penalties


def test_rf2_stop_go_issued_at_pit_exit_and_served_when_stopped() -> None:
    """rF2 probe: count 0 -> 1 at the pit exit, 1 -> 0 the moment the car stopped in its box."""
    events = _rf2_events([
        dict(mPitState=4, mNumPenalties=0),
        dict(mPitState=0, mNumPenalties=1),
        dict(mPitState=2, mNumPenalties=1),
        dict(mPitState=3, mNumPenalties=0),
    ])
    assert [e.code for e in events] == ["PENA", "SGSV"]
    issued = events[0].payload
    assert (issued["category"], issued["is_player"], issued["pending_penalties"]) == ("penalty", True, 1)
    assert "does not say" in issued["summary"] and "penalty_seconds" not in issued
    assert events[1].payload["penalty"] == "served_while_stopped"


def test_lmu_time_penalty_served_during_the_stop() -> None:
    """LMU probe: a 10 s time penalty (count 0 -> 1 after the line) cleared while stopped (4)."""
    events = _lmu_events([
        (dict(mPitState=0, mNumPenalties=0), {}),
        (dict(mPitState=0, mNumPenalties=1), {}),
        (dict(mPitState=2, mNumPenalties=1), {}),
        (dict(mPitState=4, mNumPenalties=0), {}),
    ])
    assert [e.code for e in events] == ["PENA", "SGSV"]
    assert events[1].payload["penalty"] == "served_while_stopped"


def test_served_while_stopped_prompt_does_not_name_the_type() -> None:
    from racing.app.agent.voice.events import format_proactive_event_prompt
    from racing.common.canonical import EventRecord

    ev = EventRecord(id=1, session_id=1, type="penalty_served", priority=2, lap=3, created_at=0.0,
                     payload={"penalty": "served_while_stopped", "is_player": True})
    text = format_proactive_event_prompt(ev, None)
    assert "without naming its type" in text and "drive-through penalty" not in text


def test_lmu_drive_through_served_at_pit_exit() -> None:
    """LMU probe: a drive-through stays in state 2 and clears as the car leaves the pit lane."""
    events = _lmu_events([
        (dict(mPitState=0, mNumPenalties=1), {}),
        (dict(mPitState=2, mNumPenalties=1), {}),
        (dict(mPitState=0, mNumPenalties=0), {}),
    ])
    assert [e.code for e in events] == ["DTSV"]


def test_lmu_track_limit_points_warn_on_every_step() -> None:
    events = _lmu_events([
        ({}, dict(mTrackLimitsSteps=0)),
        ({}, dict(mTrackLimitsSteps=1)),  # 0.25 points: the first cut kept
        ({}, dict(mTrackLimitsSteps=1)),  # cuts given back: no change
        ({}, dict(mTrackLimitsSteps=3)),  # 0.75
    ])
    assert [(e.code, e.payload["category"]) for e in events] == [("PENA", "warning"), ("PENA", "warning")]
    assert events[0].payload["summary"] == "Track limits: 0.25 penalty points; a penalty follows at 5 points"
    assert events[1].payload["track_limits_points"] == 0.75


def test_counters_reset_with_the_session_silently() -> None:
    decoder = RF2_SPEC.build_decoder()
    seen = []
    for i, (et, count) in enumerate([(300.0, 2), (301.0, 2), (0.5, 0), (1.5, 0)]):
        frame = decoder.decode(rf2_snapshot(*rf2_blocks(info(mCurrentET=et), [car(0, 1, mIsPlayer=True, mNumPenalties=count)],
                                                       [tel(0)]), 10.0 + i, 2 * i + 1))
        seen.extend(frame.native_events)
    assert seen == []  # the restart zeroed the counter: not a served penalty


# ------------------------------------------------------------------------------ game rules


def test_rf2_and_lmu_game_rules() -> None:
    assert rules_for("rf2").refueling_allowed and rules_for("lmu").refueling_allowed
    assert rules_for("lmu").tyre_wear_cliff_pct == rules_for("rf2").tyre_wear_cliff_pct == 35.0
    lmu = get_game_prompt("lmu") or ""
    assert "Virtual energy" in lmu and "limiting resource" in lmu and "blue flags" in lmu
    assert "not whether it is a drive-through or a stop-and-go" in (get_game_prompt("rf2") or "")


# ------------------------------------------------------------------------------ fuel maths


@pytest.mark.parametrize(
    ("time_left", "lap_s", "fraction", "expected"),
    [
        (210.0, 100.0, 0.9, 2.1),  # 10 s to the line, 200 s left: two more laps
        (5.0, 100.0, 0.9, 0.1),  # the clock runs out on this lap: finish it, then done
        (0.0, 100.0, 0.5, 0.5),
        (300.0, 100.0, 0.0, 3.0),
    ],
)
def test_timed_laps_remaining(time_left: float, lap_s: float, fraction: float, expected: float) -> None:
    assert _timed_laps_remaining(time_left, lap_s, fraction) == expected


def _sample(i: int, lap: int, energy: float, in_pits: bool = False) -> SampleRecord:
    return SampleRecord(id=i, session_id=1, lap_number=lap, sector=1, recorded_at=float(i), game_time_s=None,
                        own_car=OwnCarState(in_pits=in_pits), fuel=FuelState(virtual_energy_pct=energy))


def test_energy_per_lap_skips_refills_pit_laps_and_the_current_lap() -> None:
    boundary = [
        _sample(1, 1, 100.0), _sample(2, 1, 98.0),  # standing start: ignored when other laps exist
        _sample(3, 2, 98.0), _sample(4, 2, 96.5),  # 1.5
        _sample(5, 3, 96.5, in_pits=True), _sample(6, 3, 100.0),  # pit lap with refill
        _sample(7, 4, 100.0), _sample(8, 4, 98.6),  # 1.4
        _sample(9, 5, 98.6), _sample(10, 5, 98.0),  # in progress
    ]
    assert _derive_energy_per_lap(boundary) == (1.45, 2)
    assert _derive_energy_per_lap([_sample(1, 1, 100.0)]) == (None, 0)


# ------------------------------------------------------------------------------ end to end (LMU)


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


def test_lmu_timed_race_energy_penalties_through_sampler_and_tools(tmp_path: Path) -> None:
    rec = tmp_path / "lmu.rec"
    _write_lmu_timed_race(rec)
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    try:
        buf = ReplayBuffer(rec, speed=0.0)
        Sampler(buffer=buf, decoder=default_registry().get("lmu").build_decoder(), conn=conn,
                clock=lambda: buf.last_timestamp_s).run_replay()
        end = buf.last_timestamp_s
        events = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT type, payload FROM events ORDER BY id")]
        issued = [p for t, p in events if t == "penalty_issued"]
        assert [p["category"] for p in issued] == ["warning", "penalty", "warning"]
        served = [p for t, p in events if t == "penalty_served"]
        assert [p["penalty"] for p in served] == ["drive_through"]

        with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
            fuel = h.call("get_fuel_status", {})
            assert fuel.available, fuel.reason
            data = fuel.data
            assert data["race_laps_remaining_source"] == "timed_estimate"
            assert data["race_laps_remaining"] == pytest.approx(2.1, abs=0.05)
            energy = data["energy"]
            assert energy["available"] and energy["energy_per_lap_pct"] == pytest.approx(1.5, abs=0.05)
            assert energy["virtual_energy_pct"] == pytest.approx(94.15, abs=0.1)
            assert energy["energy_margin_laps"] > 50 and energy["energy_saving_needed"] is False
            assert data["limiting_resource"] == "energy"
    finally:
        conn.close()


def test_fuel_status_has_no_energy_section_for_rf2(tmp_path: Path) -> None:
    from test_phase5_rf2 import _write_rf2_race

    rec = tmp_path / "rf2.rec"
    _write_rf2_race(rec)
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    try:
        buf = ReplayBuffer(rec, speed=0.0)
        Sampler(buffer=buf, decoder=default_registry().get("rf2").build_decoder(), conn=conn,
                clock=lambda: buf.last_timestamp_s).run_replay()
        with LocalHarness.from_db(conn, clock=lambda: buf.last_timestamp_s, stale_threshold_s=1e9) as h:
            data = h.call("get_fuel_status", {}).data
            assert "energy" not in data and "limiting_resource" not in data
    finally:
        conn.close()


def _penalty_event(**payload: object):
    from racing.common.canonical import EventRecord

    return EventRecord(id=1, session_id=1, type="penalty_issued", priority=2, lap=2, created_at=0.0,
                       payload={"is_player": True, **payload})


def test_track_limits_warning_is_an_optional_gentle_reminder() -> None:
    from racing.app.agent.voice.base import Turn
    from racing.app.agent.voice.events import (
        event_turn_tag,
        format_proactive_event_prompt,
        is_silent_optional_turn,
    )

    lmu = _penalty_event(penalty="track_limits_warning", infringement="track_limits", category="warning",
                         summary="Track limits: 0.25 penalty points; a penalty follows at 5 points",
                         track_limits_points=0.25)
    ams2 = _penalty_event(penalty="warning", infringement="track_limits_or_driving_standards",
                          category="warning", summary="Black-and-white flag: warning")
    drive_through = _penalty_event(penalty="drive_through", infringement="unknown", category="penalty",
                                   summary="Drive-through penalty")
    for ev in (lmu, ams2):
        assert event_turn_tag(ev) == "[event:track_limits_warning]"
        text = format_proactive_event_prompt(ev, None)
        assert "OPTIONAL" in text and "only the word: silent" in text and "never call it a penalty" in text
        assert is_silent_optional_turn(Turn(text_in=event_turn_tag(ev), text_out="silent"))
    assert "0.25 penalty points" in format_proactive_event_prompt(lmu, None)

    # A real penalty is never optional: a "silent" reply is not swallowed.
    assert event_turn_tag(drive_through) == "[event:penalty_issued]"
    assert "OPTIONAL" not in format_proactive_event_prompt(drive_through, None)
    assert not is_silent_optional_turn(Turn(text_in=event_turn_tag(drive_through), text_out="silent"))
