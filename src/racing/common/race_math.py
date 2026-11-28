"""Race arithmetic shared by the sampler, the harness and the agent."""

from __future__ import annotations


def lap_fraction(lap_distance_m: float | None, track_length_m: float | None) -> float:
    """How much of the current lap is done (0..1); 0 when distance or track length is unknown."""
    if lap_distance_m is None or track_length_m is None or track_length_m <= 0.0:
        return 0.0
    return min(1.0, max(0.0, lap_distance_m / track_length_m))


def race_laps_remaining(total_laps: int, current_lap: int, fraction: float = 0.0) -> float:
    """Laps still to drive in a lap race, counting the rest of the current lap."""
    if current_lap > total_laps:
        return 0.0
    return max(0.0, (total_laps - current_lap + 1) - fraction)
