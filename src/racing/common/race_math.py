"""Race arithmetic shared by the sampler, the harness and the agent."""

from __future__ import annotations

import math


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


def laps_after_current(total_laps: int, current_lap: int) -> int:
    """Whole laps still to start after the current one (0 on the final lap)."""
    return max(0, int(total_laps) - int(current_lap))


def timed_laps_remaining(time_left_s: float, lap_s: float, fraction: float) -> float:
    """Laps still to drive in a timed race: finish this lap, then every lap started before
    the clock runs out, plus the lap in progress at zero (approximates the leader's pace)."""
    rest_of_lap = 1.0 - min(1.0, max(0.0, fraction))
    after_this_lap = time_left_s - rest_of_lap * lap_s
    extra = math.ceil(after_this_lap / lap_s) if after_this_lap > 0.0 else 0
    return round(rest_of_lap + extra, 2)
