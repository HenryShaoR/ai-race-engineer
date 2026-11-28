"""FuelRule: debounced preset low-fuel threshold alerts."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, SessionType
from racing.common.events.catalog import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


class FuelRule(EventRule):
    """Emits low_fuel events once remaining fuel or race fuel margin crosses preset thresholds."""

    def __init__(
        self,
        thresholds_laps: tuple[float, ...] = (5.0, 3.0, 2.0, 1.0),
        margin_thresholds_laps: tuple[float, ...] = (-0.1, -0.5, -1.0, -2.0),
        debounce_samples: int = 2,
    ) -> None:
        self.thresholds_laps = tuple(sorted((float(t) for t in thresholds_laps), reverse=True))
        self.margin_thresholds_laps = tuple(
            sorted((float(t) for t in margin_thresholds_laps), reverse=True)
        )
        self.debounce_samples = max(1, int(debounce_samples))
        self._emitted_thresholds: set[float] = set()
        self._emitted_margin_thresholds: set[float] = set()
        self._pending_key: tuple[str, float] | None = None
        self._streak = 0
        self._reconcile_after_rewind: bool = False

    def reset(self) -> None:
        self._emitted_thresholds.clear()
        self._emitted_margin_thresholds.clear()
        self._pending_key = None
        self._streak = 0
        self._reconcile_after_rewind = False

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed:
            self.reset()
        elif ctx.rewound:
            self._pending_key = None
            self._streak = 0
            self._reconcile_after_rewind = True
        if frame.fuel is None:
            return []

        remaining = (
            float(frame.fuel.fuel_remaining_laps)
            if frame.fuel.fuel_remaining_laps is not None
            else None
        )
        margin: float | None = None
        if frame.fuel.fuel_margin_laps is not None:
            margin = float(frame.fuel.fuel_margin_laps)
        elif (
            remaining is not None
            and frame.session is not None
            and frame.session.session_type == SessionType.RACE
            and frame.session.total_laps is not None
            and frame.session.total_laps > 0
            and frame.own_car is not None
            and frame.own_car.current_lap is not None
        ):
            curr_lap = frame.own_car.current_lap
            total_laps = frame.session.total_laps
            if curr_lap > total_laps:
                race_rem = 0.0
            else:
                lap_dist = frame.own_car.lap_distance_m
                track_len = frame.session.track_length_m
                lap_frac = (
                    min(1.0, max(0.0, lap_dist / track_len))
                    if (
                        lap_dist is not None
                        and track_len is not None
                        and track_len > 0.0
                    )
                    else 0.0
                )
                race_rem = max(0.0, (total_laps - curr_lap + 1) - lap_frac)
            margin = remaining - race_rem

        if remaining is None and margin is None:
            return []

        if self._reconcile_after_rewind:
            if margin is not None and margin >= 0.0:
                self._emitted_thresholds.clear()
                self._emitted_margin_thresholds.clear()
            else:
                if remaining is not None:
                    self._emitted_thresholds = {
                        t for t in self._emitted_thresholds if remaining <= t
                    }
                if margin is not None:
                    self._emitted_margin_thresholds = {
                        m for m in self._emitted_margin_thresholds if margin <= m
                    }
            self._reconcile_after_rewind = False

        if margin is not None and margin >= 0.0:
            self._pending_key = None
            self._streak = 0
            return []

        crossed_tank = [
            t
            for t in self.thresholds_laps
            if remaining is not None
            and remaining <= t
            and t not in self._emitted_thresholds
        ]
        crossed_margin = [
            m
            for m in self.margin_thresholds_laps
            if margin is not None
            and margin <= m
            and m not in self._emitted_margin_thresholds
        ]

        candidate_key: tuple[str, float] | None
        if crossed_tank:
            candidate_key = ("tank", min(crossed_tank))
        elif crossed_margin:
            candidate_key = ("margin", min(crossed_margin))
        else:
            candidate_key = None

        if candidate_key is None:
            self._pending_key = None
            self._streak = 0
            return []

        if candidate_key == self._pending_key:
            self._streak += 1
        else:
            self._pending_key = candidate_key
            self._streak = 1

        if self._streak < self.debounce_samples:
            return []

        self._pending_key = None
        self._streak = 0

        spec = EVENT_CATALOG["low_fuel"]
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        valid_until = frame.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None

        kind, tightest = candidate_key
        if kind == "tank":
            for t in crossed_tank:
                self._emitted_thresholds.add(t)
            for m in crossed_margin:
                self._emitted_margin_thresholds.add(m)
            payload: dict[str, Any] = {
                "threshold_laps": tightest,
                "fuel_remaining_laps": round(remaining, 2) if remaining is not None else None,
                "fuel_in_tank_kg": frame.fuel.fuel_in_tank_kg,
            }
            if margin is not None:
                payload["fuel_margin_laps"] = round(margin, 2)
            dedupe_key = f"low_fuel:{tightest}"
        else:
            for m in crossed_margin:
                self._emitted_margin_thresholds.add(m)
            payload = {
                "threshold_margin_laps": tightest,
                "fuel_margin_laps": round(margin, 2) if margin is not None else None,
                "fuel_in_tank_kg": frame.fuel.fuel_in_tank_kg,
            }
            if remaining is not None:
                payload["fuel_remaining_laps"] = round(remaining, 2)
            dedupe_key = f"low_fuel:margin:{tightest}"

        return [
            EmittedEvent(
                event_type="low_fuel",
                priority=spec.priority,
                lap=lap,
                created_at=frame.timestamp_s,
                valid_until=valid_until,
                dedupe_key=dedupe_key,
                payload=payload,
            )
        ]
