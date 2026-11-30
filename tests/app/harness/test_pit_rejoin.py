"""Pit rejoin estimate: pending penalties and where the player falls once the stop's time is added."""

from __future__ import annotations

from racing.app.harness.records import EventRecord
from racing.app.harness.services.pit_rejoin import pending_penalties, project


def _event(kind: str, created: float, **payload) -> EventRecord:
    return EventRecord(id=None, session_id=1, type=kind, priority=1, lap=5, created_at=created,
                       payload={"category": "penalty", "is_player": True, **payload})


def test_pending_penalties() -> None:
    events = [
        _event("penalty_issued", 10.0, penalty="drive_through"),
        _event("penalty_issued", 20.0, penalty="stop_go", stop_go_seconds=20),
        _event("penalty_issued", 25.0, penalty="stop_go"),
        _event("penalty_served", 30.0, penalty="stop_go"),
        _event("penalty_issued", 40.0, penalty="time_penalty", penalty_seconds=5),
        _event("pit_exit", 50.0),  # the 5 s above was served at this stop
        _event("penalty_issued", 60.0, penalty="time_penalty", penalty_seconds=5),
        _event("penalty_issued", 70.0, penalty="warning", category="warning"),
        _event("penalty_issued", 80.0, penalty="pending_penalty"),
    ]
    pens = pending_penalties(events)
    assert pens.drive_throughs == 1
    assert pens.stop_go_s == (10.0,)  # the first stop-and-go (20 s) was served; the second has no length: 10 s
    assert pens.time_penalty_s == 5.0
    assert pens.unknown_pending == 1
    assert pending_penalties([]).drive_throughs == 0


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
    assert project(entries, 100.0)["car_behind"] is None  # last of the cars with a gap
    assert project([{"is_player": True, "gap_to_leader_s": None}], 20.0) is None
