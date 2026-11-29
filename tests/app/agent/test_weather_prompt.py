"""weather_change prompts: a forecast is worded as a forecast, never as rain falling."""

from __future__ import annotations

from unittest import mock

from racing.app.agent.voice.events import format_proactive_event_prompt
from racing.app.harness import EventRecord, Harness


def _prompt(**payload: object) -> str:
    event = EventRecord(id=1, session_id=1, type="weather_change", priority=3, lap=9, created_at=100.0,
                        valid_until=160.0, dedupe_key=None, payload=payload)
    return format_proactive_event_prompt(event, mock.create_autospec(Harness, instance=True))


def test_a_likely_forecast_is_not_rain() -> None:
    prompt = _prompt(kind="forecast", rain_likely=True, rain_chance_pct=60.0)
    assert "forecast" in prompt and "rain is likely soon" in prompt
    assert "NOT raining yet" in prompt


def test_a_forecast_turning_dry() -> None:
    assert "rain is no longer expected" in _prompt(kind="forecast", rain_likely=False, rain_chance_pct=30.0)


def test_rain_now_names_the_steps_and_direction() -> None:
    prompt = _prompt(kind="rain", previous="dry", current="light", rain_pct=30.0, direction="worsening")
    assert "dry to light, worsening" in prompt and "forecast" not in prompt
