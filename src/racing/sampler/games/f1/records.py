"""Per-car F1 UDP records as named tuples, one layout per game year.

Field names follow the EA spec without the ``m_`` prefix, in snake case. Arrays of four wheels
are expanded in the game's order: rear left, rear right, front left, front right.
"""

from __future__ import annotations

import struct
from collections import namedtuple
from typing import Any

F1_WHEELS = ("rl", "rr", "fl", "fr")


def wheels(name: str) -> list[str]:
    return [f"{name}_{w}" for w in F1_WHEELS]


class CarRecord:
    """A per-car struct whose unpacked values are a named tuple."""

    def __init__(self, name: str, fmt: str, fields: list[str]) -> None:
        self.struct = struct.Struct(fmt)
        self.type = namedtuple(name, fields)  # type: ignore[misc]
        count = len(self.struct.unpack(bytes(self.struct.size)))
        if count != len(fields):
            raise ValueError(f"{name}: {count} values in {fmt!r}, {len(fields)} names")

    @property
    def size(self) -> int:
        return self.struct.size

    def unpack_from(self, buffer: bytes, offset: int) -> Any:
        return self.type._make(self.struct.unpack_from(buffer, offset))

    def pack(self, *values: Any) -> bytes:
        return self.struct.pack(*values)


LAP_DATA = CarRecord("LapData", "<IIHBHBHBHBfffBBBBBBBBBBBBBBBHHBfB", [
    "last_lap_time_ms", "current_lap_time_ms",
    "sector1_ms_part", "sector1_minutes_part", "sector2_ms_part", "sector2_minutes_part",
    "delta_to_car_in_front_ms_part", "delta_to_car_in_front_minutes_part",
    "delta_to_race_leader_ms_part", "delta_to_race_leader_minutes_part",
    "lap_distance", "total_distance", "safety_car_delta",
    "car_position", "current_lap_num", "pit_status", "num_pit_stops", "sector", "current_lap_invalid",
    "penalties", "total_warnings", "corner_cutting_warnings",
    "num_unserved_drive_through_pens", "num_unserved_stop_go_pens",
    "grid_position", "driver_status", "result_status",
    "pit_lane_timer_active", "pit_lane_time_in_lane_ms", "pit_stop_timer_ms", "pit_stop_should_serve_pen",
    "speed_trap_fastest_speed", "speed_trap_fastest_lap",
])

_TELEMETRY_FIELDS = [
    "speed", "throttle", "steer", "brake", "clutch", "gear", "engine_rpm", "drs",
    "rev_lights_percent", "rev_lights_bit_value",
    *wheels("brake_temp"), *wheels("surface_temp"), *wheels("inner_temp"),
    "engine_temp", *wheels("pressure"), *wheels("surface_type"),
]
CAR_TELEMETRY_25 = CarRecord("CarTelemetry", "<HfffBbHBBH4H4B4BH4f4B", _TELEMETRY_FIELDS)
# F1 26 narrows engine_temp from uint16 to uint8.
CAR_TELEMETRY_26 = CarRecord("CarTelemetry", "<HfffBbHBBH4H4B4BB4f4B", _TELEMETRY_FIELDS)

_STATUS_HEAD = [
    "traction_control", "anti_lock_brakes", "fuel_mix", "front_brake_bias", "pit_limiter_status",
    "fuel_in_tank", "fuel_capacity", "fuel_remaining_laps", "max_rpm", "idle_rpm", "max_gears",
    "drs_allowed", "drs_activation_distance", "actual_tyre_compound", "visual_tyre_compound",
    "tyres_age_laps", "vehicle_fia_flags", "engine_power_ice", "engine_power_mguk",
    "ers_store_energy", "ers_deploy_mode", "ers_harvested_this_lap_mguk", "ers_harvested_this_lap_mguh",
]
CAR_STATUS_25 = CarRecord("CarStatus", "<BBBBBfffHHBBHBBBbfffBfffB", [
    *_STATUS_HEAD, "ers_deployed_this_lap", "network_paused",
])
# F1 26 adds the per-lap harvest limit before ers_deployed_this_lap.
CAR_STATUS_26 = CarRecord("CarStatus", "<BBBBBfffHHBBHBBBbfffBffffB", [
    *_STATUS_HEAD, "ers_harvest_limit_per_lap", "ers_deployed_this_lap", "network_paused",
])

CAR_MOTION = CarRecord("CarMotion", "<6f6h6f", [
    "world_x", "world_y", "world_z", "vel_x", "vel_y", "vel_z",
    "fwd_x", "fwd_y", "fwd_z", "right_x", "right_y", "right_z",
    "g_lat", "g_long", "g_vert", "yaw", "pitch", "roll",
])

# F1 26 shortened CarMotionData to 54 bytes (24 cars in a 1325-byte packet, checked against a
# recording). Position and velocity still come first; only they are read, the rest is skipped.
CAR_MOTION_26 = CarRecord("CarMotion26", "<6f30x", ["world_x", "world_y", "world_z", "vel_x", "vel_y", "vel_z"])

CAR_DAMAGE = CarRecord("CarDamage", "<4f4B4B4B18B", [
    *wheels("tyre_wear"), *wheels("tyre_damage"), *wheels("brake_damage"), *wheels("tyre_blisters"),
    "front_left_wing_damage", "front_right_wing_damage", "rear_wing_damage", "floor_damage",
    "diffuser_damage", "sidepod_damage", "drs_fault", "ers_fault", "gearbox_damage", "engine_damage",
    "engine_mguh_wear", "engine_es_wear", "engine_ce_wear", "engine_ice_wear", "engine_mguk_wear",
    "engine_tc_wear", "engine_blown", "engine_seized",
])

CAR_TELEMETRY_2 = CarRecord("CarTelemetry2", "<BBHBBHBB", [
    "active_aero_mode", "active_aero_available", "active_aero_activation_distance",
    "overtake_available", "overtake_active", "overtake_activation_distance",
    "regulations_2026", "driving_wrong_way",
])

# Session History (packet 11): a summary naming the laps of the car's bests, then its laps.
SESSION_HISTORY_SUMMARY = CarRecord("SessionHistorySummary", "<7B", [
    "car_idx", "num_laps", "num_tyre_stints",
    "best_lap_time_lap_num", "best_sector1_lap_num", "best_sector2_lap_num", "best_sector3_lap_num",
])
LAP_HISTORY = CarRecord("LapHistory", "<IHBHBHBB", [
    "lap_time_in_ms",
    "sector1_ms_part", "sector1_minutes_part", "sector2_ms_part", "sector2_minutes_part",
    "sector3_ms_part", "sector3_minutes_part", "lap_valid_bit_flags",
])
MAX_LAPS_IN_HISTORY = 100
