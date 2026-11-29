"""WeatherRule: rain steps and weather names that hold for 20 s, and the forecast with hysteresis."""

from __future__ import annotations

import pytest

from racing.common.canonical import OwnCarState, WeatherState
from racing.common.events.catalog import EventType
from racing.sampler.rules.weather import RainStep, WeatherRule
from tests.support.rules import RuleDriver, frame


def _f(ts: float, rain: float | None = 0.0, condition: str | None = None, chance: float | None = None,
       grip: str | None = None):
    weather = WeatherState(rain_pct=rain, weather_condition=condition, rain_chance_pct=chance, track_grip=grip)
    return frame(ts, weather=weather, own_car=OwnCarState(current_lap=7))


def _payloads(events) -> list[dict]:
    assert all(ev.event_type == EventType.WEATHER_CHANGE for ev in events)
    return [ev.payload for ev in events]


@pytest.mark.parametrize(
    ("rain", "step"),
    [(0.0, "dry"), (9.9, "dry"), (10.0, "light"), (39.9, "light"), (40.0, "wet"), (74.9, "wet"), (75.0, "heavy")],
)
def test_rain_steps(rain: float, step: str) -> None:
    assert RainStep.of(rain) == step


def test_rain_must_hold_for_20_seconds() -> None:
    drive = RuleDriver(WeatherRule())
    assert drive(_f(0, 0.0)) == []
    assert drive.run([_f(t, 30.0, grip="damp") for t in range(1, 21)]) == []  # held 19 s
    (ev,) = drive(_f(21, 30.0, grip="damp"))
    assert ev.payload == {"kind": "rain", "previous": "dry", "current": "light", "rain_pct": 30.0,
                          "direction": "worsening", "track_grip": "damp"}
    assert (ev.dedupe_key, ev.lap) == ("weather:rain:light", 7)
    assert drive.run([_f(t, 35.0) for t in range(22, 60)]) == []  # same step: once


def test_a_shower_shorter_than_the_hold_is_not_announced() -> None:
    drive = RuleDriver(WeatherRule())
    frames = [_f(0, 0.0), *[_f(t, 50.0) for t in range(1, 15)], *[_f(t, 0.0) for t in range(15, 60)]]
    assert drive.run(frames) == []


def test_rain_easing_is_improving() -> None:
    drive = RuleDriver(WeatherRule())
    drive(_f(0, 80.0))
    events = drive.run([_f(t, 45.0) for t in range(1, 30)])
    assert [(p["previous"], p["current"], p["direction"]) for p in _payloads(events)] == [
        ("heavy", "wet", "improving")]


def test_the_first_sample_is_not_a_change() -> None:
    drive = RuleDriver(WeatherRule())
    assert drive.run([_f(t, 80.0, "storm", chance=90.0) for t in range(60)]) == []


def test_a_new_weather_name_that_holds() -> None:
    drive = RuleDriver(WeatherRule())
    drive(_f(0, 0.0, "clear"))
    events = drive.run([_f(t, 0.0, "overcast") for t in range(1, 30)])
    assert _payloads(events) == [{"kind": "condition", "previous": "clear", "current": "overcast", "rain_pct": 0.0}]


def test_a_name_and_rain_step_changing_together_send_one_event() -> None:
    drive = RuleDriver(WeatherRule())  # F1: light rain is both a name and 35 % rain now
    drive(_f(0, 0.0, "overcast"))
    events = drive.run([_f(t, 35.0, "light_rain") for t in range(1, 30)])
    assert [(p["kind"], p["current"], p["weather_condition"]) for p in _payloads(events)] == [
        ("rain", "light", "light_rain")]


def test_forecast_hysteresis() -> None:
    drive = RuleDriver(WeatherRule())
    assert drive(_f(0, chance=20.0)) == []
    assert drive(_f(1, chance=49.0)) == []
    (ev,) = drive(_f(2, chance=55.0))
    assert ev.payload == {"kind": "forecast", "rain_likely": True, "rain_chance_pct": 55.0}
    assert ev.dedupe_key == "weather:forecast:rain"
    assert drive.run([_f(3, chance=45.0), _f(4, chance=52.0), _f(5, chance=40.0)]) == []  # between 40 and 50
    (ev,) = drive(_f(6, chance=35.0))
    assert ev.payload["rain_likely"] is False and ev.dedupe_key == "weather:forecast:dry"
    assert drive(_f(7, chance=45.0)) == []


def test_a_rewind_starts_again_from_the_restored_weather() -> None:
    drive = RuleDriver(WeatherRule())
    drive(_f(0, 0.0))
    assert len(drive.run([_f(t, 50.0) for t in range(1, 30)])) == 1
    assert drive(_f(30, 0.0), rewind_to=0.5) == []
    assert drive.run([_f(t, 0.0) for t in range(31, 60)]) == []  # back to dry is not news


def test_a_new_session_starts_over() -> None:
    drive = RuleDriver(WeatherRule())
    drive(_f(0, 0.0))
    drive.run([_f(t, 50.0) for t in range(1, 10)])  # wet for 9 s, not yet announced
    assert drive(_f(10, 50.0), new_session=True) == []
    assert drive.run([_f(t, 50.0) for t in range(11, 60)]) == []


def test_games_without_weather_emit_nothing() -> None:
    drive = RuleDriver(WeatherRule())
    assert drive.run([_f(t, rain=None) for t in range(30)] + [frame(40.0)]) == []
