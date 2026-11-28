"""Base GameDecoder interface and canonical field registry."""

from __future__ import annotations

from abc import ABC, abstractmethod

from racing.common.canonical import CanonicalFrame, Provenance
from racing.sampler.buffers.base import RawSnapshot

ALL_CANONICAL_FIELDS: tuple[str, ...] = (
    # session
    "session.game_id",
    "session.session_uid",
    "session.session_type",
    "session.track_name",
    "session.total_laps",
    "session.session_time_left_s",
    "session.track_length_m",
    "session.additional_laps",
    # standings
    "standings.player_car_index",
    "standings.entries",
    # own_car
    "own_car.position",
    "own_car.current_lap",
    "own_car.current_lap_time_ms",
    "own_car.last_lap_time_ms",
    "own_car.best_lap_time_ms",
    "own_car.sector",
    "own_car.sector1_time_ms",
    "own_car.sector2_time_ms",
    "own_car.current_lap_invalid",
    "own_car.last_lap_invalid",
    "own_car.lap_distance_m",
    "own_car.speed_kph",
    "own_car.gear",
    "own_car.rpm",
    "own_car.drs_allowed",
    "own_car.drs_active",
    "own_car.in_pits",
    "own_car.pit_limiter",
    "own_car.ers_deploy_mode",
    "own_car.wing_damage_fl_pct",
    "own_car.wing_damage_fr_pct",
    "own_car.brake_bias_pct",
    "own_car.tc_level",
    "own_car.abs_level",
    "own_car.engine_map",
    "own_car.mandatory_pit_done",
    # fuel
    "fuel.fuel_in_tank_kg",
    "fuel.fuel_capacity_kg",
    "fuel.fuel_remaining_laps",
    "fuel.fuel_margin_laps",
    "fuel.virtual_energy_pct",
    # tyres
    "tyres.compound",
    "tyres.visual_compound",
    "tyres.age_laps",
    "tyres.fl.wear_pct",
    "tyres.fl.surface_temp_c",
    "tyres.fl.inner_temp_c",
    "tyres.fl.pressure_psi",
    "tyres.fl.brake_temp_c",
    "tyres.fl.brake_pad_mm",
    "tyres.fr.wear_pct",
    "tyres.fr.surface_temp_c",
    "tyres.fr.inner_temp_c",
    "tyres.fr.pressure_psi",
    "tyres.fr.brake_temp_c",
    "tyres.fr.brake_pad_mm",
    "tyres.rl.wear_pct",
    "tyres.rl.surface_temp_c",
    "tyres.rl.inner_temp_c",
    "tyres.rl.pressure_psi",
    "tyres.rl.brake_temp_c",
    "tyres.rl.brake_pad_mm",
    "tyres.rr.wear_pct",
    "tyres.rr.surface_temp_c",
    "tyres.rr.inner_temp_c",
    "tyres.rr.pressure_psi",
    "tyres.rr.brake_temp_c",
    "tyres.rr.brake_pad_mm",
    # weather
    "weather.air_temp_c",
    "weather.track_temp_c",
    "weather.weather_condition",
    "weather.rain_pct",
    "weather.track_grip",
    # flags
    "flags.flag",
    "flags.safety_car",
    "flags.sector_flags",
)


class GameDecoder(ABC):
    """Translates raw telemetry snapshots into canonical frames with explicit capabilities."""

    game_id: str

    @abstractmethod
    def capabilities(self) -> dict[str, Provenance]:
        """Return declared Provenance for every canonical field path."""

    @abstractmethod
    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        """Decode one RawSnapshot into a CanonicalFrame."""
