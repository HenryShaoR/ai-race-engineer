"""FuelRule: debounced preset low-fuel threshold alerts."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, SessionType
from racing.common.events.catalog import EventType
from racing.common.race_math import lap_fraction, race_laps_remaining
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.debounce import Debouncer


class FuelRule(EventRule):
    """Emits low_fuel events once remaining fuel or race fuel margin crosses preset thresholds."""

    def __init__(
        self,
        thresholds_laps: tuple[float, ...] = (5.0, 3.0, 2.0, 1.0),
        margin_thresholds_laps: tuple[float, ...] = (-0.1, -0.5, -1.0, -2.0),
        debounce_samples: int = 2,
    ) -> None:
        self.thresholds_laps = tuple(sorted((float(t) for t in thresholds_laps), reverse=True))
        self.margin_thresholds_laps = tuple(sorted((float(t) for t in margin_thresholds_laps), reverse=True))
        self._debounce: Debouncer[tuple[str, float] | None] = Debouncer(None, debounce_samples)
        self._emitted_thresholds: set[float] = set()
        self._emitted_margin_thresholds: set[float] = set()
        self._reconcile_after_rewind: bool = False

    def reset(self) -> None:
        self._emitted_thresholds.clear()
        self._emitted_margin_thresholds.clear()
        self._debounce.drop_candidate()
        self._reconcile_after_rewind = False

    def on_rewind(self, to_game_time_s: float | None) -> None:
        # Keep the thresholds already announced; re-check them against the rewound fuel level.
        self._debounce.drop_candidate()
        self._reconcile_after_rewind = True

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if frame.fuel is None:
            return []
        remaining = float(frame.fuel.fuel_remaining_laps) if frame.fuel.fuel_remaining_laps is not None else None
        margin = _race_margin(frame, remaining)
        if remaining is None and margin is None:
            return []
        if self._reconcile_after_rewind:
            self._reconcile(remaining, margin)
        if margin is not None and margin >= 0.0:
            self._debounce.drop_candidate()
            return []

        crossed_tank = _crossed(self.thresholds_laps, remaining, self._emitted_thresholds)
        crossed_margin = _crossed(self.margin_thresholds_laps, margin, self._emitted_margin_thresholds)
        if crossed_tank:
            candidate = ("tank", min(crossed_tank))
        elif crossed_margin:
            candidate = ("margin", min(crossed_margin))
        else:
            self._debounce.drop_candidate()
            return []
        if not self._debounce.confirmed(candidate):
            return []
        self._debounce.drop_candidate()

        kind, tightest = candidate
        self._emitted_margin_thresholds.update(crossed_margin)
        if kind == "tank":
            self._emitted_thresholds.update(crossed_tank)
        return [self._event(frame, kind, tightest, remaining, margin)]

    def _reconcile(self, remaining: float | None, margin: float | None) -> None:
        """After a rewind, forget the thresholds the rewound fuel level is back above."""
        if margin is not None and margin >= 0.0:
            self._emitted_thresholds.clear()
            self._emitted_margin_thresholds.clear()
        else:
            if remaining is not None:
                self._emitted_thresholds = {t for t in self._emitted_thresholds if remaining <= t}
            if margin is not None:
                self._emitted_margin_thresholds = {m for m in self._emitted_margin_thresholds if margin <= m}
        self._reconcile_after_rewind = False

    @staticmethod
    def _event(
        frame: CanonicalFrame, kind: str, tightest: float, remaining: float | None, margin: float | None
    ) -> EmittedEvent:
        in_tank_kg = frame.fuel.fuel_in_tank_kg if frame.fuel is not None else None
        payload: dict[str, Any]
        if kind == "tank":
            payload = {
                "threshold_laps": tightest,
                "fuel_remaining_laps": _round2(remaining),
                "fuel_in_tank_kg": in_tank_kg,
            }
            if margin is not None:
                payload["fuel_margin_laps"] = round(margin, 2)
            dedupe_key = f"low_fuel:{tightest}"
        else:
            payload = {
                "threshold_margin_laps": tightest,
                "fuel_margin_laps": _round2(margin),
                "fuel_in_tank_kg": in_tank_kg,
            }
            if remaining is not None:
                payload["fuel_remaining_laps"] = round(remaining, 2)
            dedupe_key = f"low_fuel:margin:{tightest}"
        return EmittedEvent.from_catalog(
            event_type=EventType.LOW_FUEL,
            lap=frame.own_car.current_lap if frame.own_car is not None else None,
            created_at=frame.timestamp_s,
            dedupe_key=dedupe_key,
            payload=payload,
        )


def _round2(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def _crossed(thresholds: tuple[float, ...], value: float | None, emitted: set[float]) -> list[float]:
    if value is None:
        return []
    return [t for t in thresholds if value <= t and t not in emitted]


def _race_margin(frame: CanonicalFrame, remaining: float | None) -> float | None:
    """The game's fuel margin, or one computed from the race laps left."""
    if frame.fuel is not None and frame.fuel.fuel_margin_laps is not None:
        return float(frame.fuel.fuel_margin_laps)
    session, own = frame.session, frame.own_car
    if (
        remaining is None
        or session is None
        or session.session_type != SessionType.RACE
        or session.total_laps is None
        or session.total_laps <= 0
        or own is None
        or own.current_lap is None
    ):
        return None
    fraction = lap_fraction(own.lap_distance_m, session.track_length_m)
    return remaining - race_laps_remaining(session.total_laps, own.current_lap, fraction)
