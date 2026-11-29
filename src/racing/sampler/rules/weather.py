"""WeatherRule: rain starting, building or easing, a new weather name, and the rain forecast.

Three signals, each starting from the session's first sample (the weather then is not news):

- rain now (``weather.rain_pct``, every game but AC): grouped into steps; a new step must hold
  for ``hold_s`` before it is announced;
- the weather name (``weather.weather_condition``, F1 and ACC): a new name that holds as long.
  Where the name and the rain step change together (both come from one game value), the rain
  event carries the name and no second event is sent;
- the forecast (``weather.rain_chance_pct``, F1): rain becomes likely at 50 % and unlikely again
  below 40 %, so a forecast hovering near one value is not announced over and over.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from racing.common.canonical import CanonicalFrame, WeatherState
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.debounce import Change, Hold


class RainStep(StrEnum):
    """How hard it is raining now, driest first."""

    DRY = "dry"
    LIGHT = "light"
    WET = "wet"
    HEAVY = "heavy"

    @classmethod
    def of(cls, rain_pct: float) -> RainStep:
        if rain_pct >= 75.0:
            return cls.HEAVY
        if rain_pct >= 40.0:
            return cls.WET
        if rain_pct >= 10.0:
            return cls.LIGHT
        return cls.DRY

    @property
    def rank(self) -> int:
        return list(RainStep).index(self)


class Forecast:
    """Whether the forecast says rain is likely, with hysteresis between the two thresholds."""

    def __init__(self, likely_at_pct: float = 50.0, unlikely_below_pct: float = 40.0) -> None:
        self.likely_at_pct = likely_at_pct
        self.unlikely_below_pct = unlikely_below_pct
        self.reset()

    def reset(self) -> None:
        self.rain_likely: bool | None = None

    def observe(self, chance_pct: float) -> bool | None:
        """Feed one forecast; returns the new verdict when it flips (never on the first)."""
        if self.rain_likely is None:
            self.rain_likely = chance_pct >= self.likely_at_pct
            return None
        flipped = chance_pct < self.unlikely_below_pct if self.rain_likely else chance_pct >= self.likely_at_pct
        if not flipped:
            return None
        self.rain_likely = not self.rain_likely
        return self.rain_likely


class WeatherRule(EventRule):
    """Emits weather_change for rain now, the weather name and the forecast."""

    def __init__(self, hold_s: float = 20.0) -> None:
        self._rain: Hold[RainStep] = Hold(hold_s)
        self._condition: Hold[str] = Hold(hold_s)
        self._forecast = Forecast()

    def reset(self) -> None:
        self._rain.reset()
        self._condition.reset()
        self._forecast.reset()

    # A rewind restores earlier weather: reset() (the default) starts again from it, so the
    # jump back is not announced as a change.

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        weather = frame.weather
        if weather is None:
            return []
        ts = frame.timestamp_s
        rain = self._rain.observe(RainStep.of(weather.rain_pct), ts) if weather.rain_pct is not None else None
        condition = (
            self._condition.observe(weather.weather_condition, ts) if weather.weather_condition is not None else None
        )
        forecast = (
            self._forecast.observe(weather.rain_chance_pct) if weather.rain_chance_pct is not None else None
        )

        payloads: list[tuple[str, dict[str, Any]]] = []
        if rain is not None:
            payloads.append((f"rain:{rain.current}", self._rain_payload(rain, weather)))
        elif condition is not None:
            payloads.append((f"condition:{condition.current}", self._condition_payload(condition, weather)))
        if forecast is not None:
            payloads.append((
                f"forecast:{'rain' if forecast else 'dry'}",
                {"kind": "forecast", "rain_likely": forecast, "rain_chance_pct": weather.rain_chance_pct},
            ))
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        return [
            EmittedEvent.from_catalog(
                EventType.WEATHER_CHANGE, lap=lap, created_at=ts, dedupe_key=f"weather:{key}", payload=payload
            )
            for key, payload in payloads
        ]

    @staticmethod
    def _rain_payload(change: Change[RainStep], weather: WeatherState) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": "rain",
            "previous": change.previous.value,
            "current": change.current.value,
            "rain_pct": weather.rain_pct,
            "direction": "worsening" if change.current.rank > change.previous.rank else "improving",
        }
        if weather.weather_condition is not None:
            payload["weather_condition"] = weather.weather_condition
        if weather.track_grip is not None:
            payload["track_grip"] = weather.track_grip
        return payload

    @staticmethod
    def _condition_payload(change: Change[str], weather: WeatherState) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": "condition", "previous": change.previous, "current": change.current}
        if weather.rain_pct is not None:
            payload["rain_pct"] = weather.rain_pct
        if weather.track_grip is not None:
            payload["track_grip"] = weather.track_grip
        return payload
