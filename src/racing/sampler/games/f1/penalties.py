"""F1 PENA event decoding: penalty/infringement names, category, and an unambiguous summary.

The raw PENA ``time`` byte means "time gained, or time spent doing action" and is only a penalty
duration for time penalties. Passing it through raw made warnings sound like "5 second penalties",
so the decoded payload only exposes ``penalty_seconds`` for actual time penalties.
"""

from __future__ import annotations

from typing import Any

from racing.common.events.penalties import PenaltyCategory, PenaltyKind

NOT_APPLICABLE = 255

PENALTY_TYPES: dict[int, PenaltyKind | str] = {
    0: PenaltyKind.DRIVE_THROUGH,
    1: PenaltyKind.STOP_GO,
    2: "grid_penalty",
    3: "penalty_reminder",
    4: PenaltyKind.TIME_PENALTY,
    5: PenaltyKind.WARNING,
    6: PenaltyKind.DISQUALIFIED,
    7: "removed_from_formation_lap",
    8: "parked_too_long_timer",
    9: "tyre_regulations",
    10: "this_lap_invalidated",
    11: "this_and_next_lap_invalidated",
    12: "this_lap_invalidated_without_reason",
    13: "this_and_next_lap_invalidated_without_reason",
    14: "this_and_previous_lap_invalidated",
    15: "this_and_previous_lap_invalidated_without_reason",
    16: "retired",
    17: "black_flag_timer",
}

INFRINGEMENT_TYPES: dict[int, str] = {
    0: "blocking_by_slow_driving",
    1: "blocking_by_wrong_way_driving",
    2: "reversing_off_the_start_line",
    3: "big_collision",
    4: "small_collision",
    5: "collision_failed_to_hand_back_position_single",
    6: "collision_failed_to_hand_back_position_multiple",
    7: "corner_cutting_gained_time",
    8: "corner_cutting_overtake_single",
    9: "corner_cutting_overtake_multiple",
    10: "crossed_pit_exit_lane",
    11: "ignoring_blue_flags",
    12: "ignoring_yellow_flags",
    13: "ignoring_drive_through",
    14: "too_many_drive_throughs",
    15: "drive_through_reminder_serve_within_n_laps",
    16: "drive_through_reminder_serve_this_lap",
    17: "pit_lane_speeding",
    18: "parked_for_too_long",
    19: "ignoring_tyre_regulations",
    20: "too_many_penalties",
    21: "multiple_warnings",
    22: "approaching_disqualification",
    23: "tyre_regulations_select_single",
    24: "tyre_regulations_select_multiple",
    25: "lap_invalidated_corner_cutting",
    26: "lap_invalidated_running_wide",
    27: "corner_cutting_ran_wide_gained_time_minor",
    28: "corner_cutting_ran_wide_gained_time_significant",
    29: "corner_cutting_ran_wide_gained_time_extreme",
    30: "lap_invalidated_wall_riding",
    31: "lap_invalidated_flashback_used",
    32: "lap_invalidated_reset_to_track",
    33: "blocking_the_pitlane",
    34: "jump_start",
    35: "safety_car_to_car_collision",
    36: "safety_car_illegal_overtake",
    37: "safety_car_exceeding_allowed_pace",
    38: "virtual_safety_car_exceeding_allowed_pace",
    39: "formation_lap_below_allowed_speed",
    40: "formation_lap_parking",
    41: "retired_mechanical_failure",
    42: "retired_terminally_damaged",
    43: "safety_car_falling_too_far_back",
    44: "black_flag_timer",
    45: "unserved_stop_go_penalty",
    46: "unserved_drive_through_penalty",
    47: "engine_component_change",
    48: "gearbox_change",
    49: "parc_ferme_change",
    50: "league_grid_penalty",
    51: "retry_penalty",
    52: "illegal_time_gain",
    53: "mandatory_pitstop",
    54: "attribute_assigned",
}

# Coarse category the agent can reason about; "penalty" means something the driver must serve
# or that changes the result. Warnings and lap invalidations are explicitly not penalties.
_CATEGORIES: dict[int, PenaltyCategory] = {
    0: PenaltyCategory.PENALTY,
    1: PenaltyCategory.PENALTY,
    2: PenaltyCategory.PENALTY,
    3: PenaltyCategory.REMINDER,
    4: PenaltyCategory.PENALTY,
    5: PenaltyCategory.WARNING,
    6: PenaltyCategory.DISQUALIFICATION,
    7: PenaltyCategory.PENALTY,
    8: PenaltyCategory.WARNING,
    9: PenaltyCategory.WARNING,
    10: PenaltyCategory.LAP_INVALIDATED,
    11: PenaltyCategory.LAP_INVALIDATED,
    12: PenaltyCategory.LAP_INVALIDATED,
    13: PenaltyCategory.LAP_INVALIDATED,
    14: PenaltyCategory.LAP_INVALIDATED,
    15: PenaltyCategory.LAP_INVALIDATED,
    16: PenaltyCategory.RETIREMENT,
    17: PenaltyCategory.WARNING,
}


def _humanize(name: str) -> str:
    return name.replace("_", " ")


def describe_penalty(
    penalty_type: int,
    infringement_type: int,
    time_s: int,
    places_gained: int,
) -> dict[str, Any]:
    """Return decoded names, category, optional penalty_seconds, and a one-line summary."""
    penalty = PENALTY_TYPES.get(penalty_type, f"unknown_{penalty_type}")
    infringement = INFRINGEMENT_TYPES.get(infringement_type, f"unknown_{infringement_type}")
    category = _CATEGORIES.get(penalty_type, PenaltyCategory.OTHER)

    out: dict[str, Any] = {
        "penalty": str(penalty),
        "infringement": infringement,
        "category": str(category),
    }
    if penalty == PenaltyKind.TIME_PENALTY and time_s != NOT_APPLICABLE and time_s > 0:
        out["penalty_seconds"] = int(time_s)
    if places_gained not in (0, NOT_APPLICABLE):
        out["places_gained"] = int(places_gained)

    if "penalty_seconds" in out:
        head = f"{out['penalty_seconds']} second time penalty"
    elif category == PenaltyCategory.WARNING and penalty == PenaltyKind.WARNING:
        head = "Warning (no time penalty)"
    else:
        head = _humanize(penalty).capitalize()
    out["summary"] = f"{head} for {_humanize(infringement)}"
    return out
