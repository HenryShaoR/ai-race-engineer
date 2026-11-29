"""Pit rejoin estimate: racing-speed time over a stretch, pit-lane loss sources, penalties, projection."""

from __future__ import annotations

from racing.app.harness.records import EventRecord
from racing.app.harness.repositories.base import LapProfile, LapRecord, PitStopRecord
from racing.app.harness.services.pit_rejoin import (
    RacingPace,
    clean_lap_s,
    lane_loss,
    pending_penalties,
    project,
    stationary_time,
    stop_lane_loss,
)

# A 5,000 m lap in 110 s: 50 m/s except a slow 1,000-2,000 m section (40 s, at 25 m/s).
PROFILE = LapProfile(lap_number=3, lap_time_s=110.0, distance_m=(0.0, 1000.0, 2000.0, 5000.0),
                     time_s=(0.0, 20.0, 60.0, 110.0))
PACE = RacingPace(track_length_m=5000.0, lap_time_s=110.0, profile=PROFILE)


def _stop(entered: float, exited: float, entry: float, exit_: float, stationary: float | None, player: bool = True):
    return PitStopRecord(car_index=0 if player else 7, is_player=player, lap=5, entered_at=entered, exited_at=exited,
                         entry_distance_m=entry, exit_distance_m=exit_, stationary_s=stationary)


def _event(kind: str, created: float, **payload) -> EventRecord:
    return EventRecord(id=None, session_id=1, type=kind, priority=1, lap=5, created_at=created,
                       payload={"category": "penalty", "is_player": True, **payload})


def test_racing_pace_follows_the_trace_and_wraps_over_the_line() -> None:
    assert PACE.seconds(1000.0, 2000.0) == 40.0
    # 4,500 m is 101.67 s into the lap and 500 m is 10 s in: 8.33 s to the line, then 10 s.
    assert abs(PACE.seconds(4500.0, 500.0) - 18.333) < 0.001
    no_trace = RacingPace(track_length_m=5000.0, lap_time_s=100.0)
    assert no_trace.seconds(4500.0, 500.0) == 20.0  # 1,000 m at the lap's average 50 m/s
    assert no_trace.seconds(None, 500.0) is None


def test_lane_loss_comes_from_the_player_then_other_cars_then_the_default() -> None:
    # The pit lane runs from 4,500 m to 500 m: 18.3 s at racing speed; 30 s in the lane, 3 s stopped.
    own = _stop(100.0, 130.0, 4500.0, 500.0, 3.0)
    assert abs(stop_lane_loss(own, PACE, 0.0) - (30.0 - 3.0 - 18.333)) < 0.01
    # Without clean laps to compare with, the player's stop is measured pit entry to pit exit.
    assert lane_loss([own], PACE, [], 20.0, 2.5) == (8.7, "your last stop this session")
    other = _stop(200.0, 232.0, 4500.0, 500.0, None, player=False)  # stationary unknown: assume 2.5 s
    loss, source = lane_loss([other], PACE, [], 20.0, 2.5)
    assert abs(loss - 11.2) < 0.06 and source.startswith("other cars")
    assert lane_loss([], PACE, [], 20.0, 2.5) == (20.0, "rough default for this game")
    garage = _stop(0.0, 900.0, 100.0, 200.0, 0.0)  # a 15-minute visit is no pit stop
    assert lane_loss([garage], PACE, [], 20.0, 2.5)[1] == "rough default for this game"


def _lap(n: int, seconds: float, valid: bool = True) -> LapRecord:
    return LapRecord(session_id=1, lap_number=n, driver_car_index=0, lap_time_ms=int(seconds * 1000), sector1_ms=None,
                     sector2_ms=None, sector3_ms=None, compound=None, fuel_start_kg=None, fuel_end_kg=None,
                     is_valid=valid, recorded_at=0.0, completed_game_time_s=None)


def test_the_players_stop_counts_in_and_out_laps_against_clean_laps() -> None:
    # The pit lane crosses the line on lap 5: in-lap 5 and out-lap 6 against clean 90 s laps, 3 s in the box.
    stop = _stop(100.0, 130.0, 4500.0, 500.0, 3.0)
    laps = [_lap(1, 99.0), _lap(2, 90.0), _lap(3, 91.0), _lap(4, 89.0), _lap(5, 100.0), _lap(6, 103.0),
            _lap(7, 95.0, valid=False)]
    assert clean_lap_s(laps, [stop]) == 90.0  # laps 2-4: lap 1, the pit laps and invalid laps are left out
    assert lane_loss([stop], PACE, laps, 20.0, 2.5) == (20.0, "your last stop this session")  # 203 - 180 - 3


def test_stationary_time_prefers_the_given_figure_then_the_last_real_stop() -> None:
    stops = [_stop(0.0, 30.0, 4500.0, 500.0, 2.8), _stop(100.0, 120.0, 4500.0, 500.0, 0.0)]  # then a drive-through
    assert stationary_time(40.0, stops, 2.5) == (40.0, "given")
    assert stationary_time(None, stops, 2.5) == (2.8, "your last stop this session")
    assert stationary_time(None, [], 2.5) == (2.5, "rough default for this game")


def test_pending_penalties() -> None:
    events = [
        _event("penalty_issued", 10.0, penalty="drive_through"),
        _event("penalty_issued", 20.0, penalty="stop_go", stop_go_seconds=20),
        _event("penalty_issued", 25.0, penalty="stop_go"),
        _event("penalty_served", 30.0, penalty="stop_go"),
        _event("penalty_issued", 40.0, penalty="time_penalty", penalty_seconds=5),
        _event("penalty_issued", 60.0, penalty="time_penalty", penalty_seconds=5),
        _event("penalty_issued", 70.0, penalty="warning", category="warning"),
        _event("penalty_issued", 80.0, penalty="pending_penalty"),
    ]
    pens = pending_penalties(events, last_stop_exit=50.0)
    assert pens.drive_throughs == 1
    assert pens.stop_go_s == (10.0,)  # the first stop-and-go (20 s) was served
    assert pens.time_penalty_s == 5.0  # the earlier 5 s was served at the stop at 50 s
    assert pens.unknown_pending == 1


def test_projection_finds_the_position_and_neighbours() -> None:
    entries = [
        {"position": 1, "car_index": 1, "driver_name": "A", "gap_to_leader_s": 0.0, "is_player": False},
        {"position": 2, "car_index": 0, "driver_name": "Me", "gap_to_leader_s": 5.0, "is_player": True},
        {"position": 3, "car_index": 2, "driver_name": "B", "gap_to_leader_s": 12.0, "is_player": False},
        {"position": 4, "car_index": 3, "driver_name": "C", "gap_to_leader_s": 30.0, "is_player": False, "in_pits": True},
        {"position": 5, "car_index": 4, "driver_name": "D", "gap_to_leader_s": None, "is_player": False},
    ]
    placed = project(entries, 20.0)  # rejoin 25 s behind the leader
    assert placed["current_position"] == 2 and placed["estimated_position"] == 3
    assert placed["car_ahead"]["driver_name"] == "B" and placed["car_ahead"]["gap_s"] == 13.0
    assert placed["car_behind"]["driver_name"] == "C" and placed["car_behind"]["gap_s"] == 5.0
    assert placed["car_behind"]["in_pits_now"] is True
    assert project([{"is_player": True, "gap_to_leader_s": None}], 20.0) is None
