"""F1 decoder: weather (rain now vs the forecast) and car damage."""

from __future__ import annotations

import pytest

from racing.common.canonical import Provenance
from racing.sampler.games.f1.auto import F1_25_SPEC
from tests.support.decode import DecodeDriver
from tests.support.f1_packets import F1_25_PACKETS


def _weather(weather: int, rain_chance_pct: int):
    drive = DecodeDriver(F1_25_SPEC.build_decoder())
    session = F1_25_PACKETS.pack_session_packet(weather=weather, rain_chance_pct=rain_chance_pct)
    return drive(1.0, f1__session=session).weather


@pytest.mark.parametrize(
    ("weather", "name", "rain_pct"),
    [(0, "clear", 0.0), (2, "overcast", 0.0), (3, "light_rain", 35.0), (4, "heavy_rain", 75.0), (5, "storm", 100.0)],
)
def test_rain_pct_is_rain_now_from_the_weather_name(weather: int, name: str, rain_pct: float) -> None:
    w = _weather(weather, rain_chance_pct=60)
    assert (w.weather_condition, w.rain_pct) == (name, rain_pct)


def test_the_forecast_goes_to_rain_chance_pct() -> None:
    w = _weather(1, rain_chance_pct=60)
    assert (w.rain_pct, w.rain_chance_pct) == (0.0, 60.0)


def _own_car(**damage: int):
    drive = DecodeDriver(F1_25_SPEC.build_decoder())
    packet = F1_25_PACKETS.pack_car_damage_packet(cars={0: damage})
    return drive(1.0, f1__car_damage=packet).own_car


def test_aero_damage_is_the_worst_aero_part() -> None:
    own = _own_car(fl_wing_damage=10, rear_wing_damage=25, floor_damage=40, diffuser_damage=5)
    assert own.aero_damage_pct == 40.0
    assert own.wing_damage_fl_pct == 10.0  # the per-wing fields stay


def test_engine_damage() -> None:
    assert _own_car(engine_damage=30).engine_damage_pct == 30.0


def test_f1_does_not_report_detached_parts_overheating_or_suspension() -> None:
    caps = F1_25_SPEC.build_decoder().capabilities()
    for name in ("part_detached", "engine_overheating", "suspension_damage_pct"):
        assert caps[f"own_car.{name}"] == Provenance.UNAVAILABLE
