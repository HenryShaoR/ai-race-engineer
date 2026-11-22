"""FuelRule: debounced preset low-fuel threshold alerts."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.common.event_types import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


class FuelRule(EventRule):
    """Emits low_fuel events once remaining fuel crosses preset lap thresholds."""

    def __init__(
        self,
        thresholds_laps: tuple[float, ...] = (5.0, 3.0, 2.0, 1.0),
        debounce_samples: int = 2,
    ) -> None:
        self.thresholds_laps = tuple(sorted((float(t) for t in thresholds_laps), reverse=True))
        self.debounce_samples = max(1, int(debounce_samples))
        self._emitted_thresholds: set[float] = set()
        self._pending_threshold: float | None = None
        self._streak = 0
        self._reconcile_after_rewind: bool = False

    def reset(self) -> None:
        self._emitted_thresholds.clear()
        self._pending_threshold = None
        self._streak = 0
        self._reconcile_after_rewind = False

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed:
            self.reset()
        elif ctx.rewound:
            self._pending_threshold = None
            self._streak = 0
            self._reconcile_after_rewind = True
        if frame.fuel is None or frame.fuel.fuel_remaining_laps is None:
            return []

        remaining = float(frame.fuel.fuel_remaining_laps)
        if self._reconcile_after_rewind:
            self._emitted_thresholds = {t for t in self._emitted_thresholds if remaining <= t}
            self._reconcile_after_rewind = False
        crossed = [
            t
            for t in self.thresholds_laps
            if remaining <= t and t not in self._emitted_thresholds
        ]
        if not crossed:
            self._pending_threshold = None
            self._streak = 0
            return []

        tightest = min(crossed)
        if tightest == self._pending_threshold:
            self._streak += 1
        else:
            self._pending_threshold = tightest
            self._streak = 1

        if self._streak < self.debounce_samples:
            return []

        for t in crossed:
            self._emitted_thresholds.add(t)
        self._pending_threshold = None
        self._streak = 0

        spec = EVENT_CATALOG["low_fuel"]
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        valid_until = frame.timestamp_s + spec.default_ttl_s if spec.default_ttl_s else None
        return [
            EmittedEvent(
                event_type="low_fuel",
                priority=spec.priority,
                lap=lap,
                created_at=frame.timestamp_s,
                valid_until=valid_until,
                dedupe_key=f"low_fuel:{tightest}",
                payload={
                    "threshold_laps": tightest,
                    "fuel_remaining_laps": round(remaining, 2),
                    "fuel_in_tank_kg": frame.fuel.fuel_in_tank_kg,
                },
            )
        ]
