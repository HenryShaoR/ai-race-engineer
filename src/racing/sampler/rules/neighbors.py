"""The cars around the player, for pit and position events."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, DriverStanding


def neighbor_context(
    frame: CanonicalFrame,
    curr_pos: int | None,
) -> dict[str, dict[str, Any]]:
    """The cars ahead of and behind the player at ``curr_pos``, with their gaps."""
    if curr_pos is None or curr_pos <= 0 or frame.standings is None or not frame.standings.entries:
        return {}

    p_idx = frame.standings.player_car_index
    player_entry: DriverStanding | None = None
    by_pos: dict[int, DriverStanding] = {}
    for entry in frame.standings.entries:
        by_pos[entry.position] = entry
        if p_idx is not None and entry.car_index == p_idx:
            player_entry = entry
    if player_entry is None:
        player_entry = by_pos.get(curr_pos)

    result: dict[str, dict[str, Any]] = {}
    ahead = by_pos.get(curr_pos - 1)
    if ahead is not None:
        result["car_ahead"] = {
            "driver_name": ahead.driver_name,
            "position": ahead.position,
            "gap_s": player_entry.gap_to_car_ahead_s if player_entry is not None else None,
        }
    behind = by_pos.get(curr_pos + 1)
    if behind is not None:
        result["car_behind"] = {
            "driver_name": behind.driver_name,
            "position": behind.position,
            "gap_s": behind.gap_to_car_ahead_s,
        }
    return result
