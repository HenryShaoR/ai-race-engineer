"""Builders for harness standings results."""

from __future__ import annotations

from racing.app.harness.services.gap import LeaderboardEntry


def leaderboard_entry(
    position: int,
    car_index: int,
    gap_to_leader_s: float | None,
    *,
    driver_name: str | None = None,
    is_player: bool = False,
    in_pits: bool = False,
) -> LeaderboardEntry:
    """A leaderboard row with the fields a test cares about; the rest neutral."""
    return LeaderboardEntry(
        position=position,
        car_index=car_index,
        driver_name=driver_name,
        current_lap=1,
        gap_to_leader_s=gap_to_leader_s,
        gap_to_leader_provenance="native",
        gap_to_car_ahead_s=None,
        gap_to_car_ahead_provenance="unavailable",
        last_lap_ms=None,
        best_lap_ms=None,
        tyre_compound=None,
        in_pits=in_pits,
        pit_stops=None,
        is_player=is_player,
    )
