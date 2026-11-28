"""The player's lap validity, keyed by the source's own lap number.

``laps`` is the source's completed-lap count, so the lap in progress is ``laps + 1``. Keying by
the source's lap counter means another transport's counter may be a frame ahead or behind
without mixing up laps.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from racing.common.canonical import OwnCarState

if TYPE_CHECKING:
    from racing.sampler.decoders.standings import CarSample


class LapValidity:
    """Per-lap invalid verdicts: ``mark`` latches (once invalid, stays invalid), ``settle`` decides."""

    def __init__(self) -> None:
        self._invalid: dict[int, bool] = {}

    def reset(self) -> None:
        self._invalid.clear()

    def mark(self, lap: int, invalid: bool) -> None:
        self._invalid[lap] = self._invalid.get(lap, False) or invalid

    def settle(self, lap: int, invalid: bool) -> None:
        self._invalid[lap] = invalid

    def is_invalid(self, lap: int | None) -> bool | None:
        return None if lap is None else self._invalid.get(lap)

    def fill(self, own: OwnCarState, current_lap: int | None, *, last_lap: bool = True) -> None:
        """Set the own car's current (and last) lap verdicts."""
        own.current_lap_invalid = self.is_invalid(current_lap)
        if last_lap:
            own.last_lap_invalid = (
                self.is_invalid(current_lap - 1) if current_lap is not None and current_lap > 1 else None
            )


class LapValidityLatch(LapValidity):
    """A lap is invalid once ``current_invalid`` was seen during it, or ``last_invalid`` after it."""

    def update(self, car: CarSample) -> None:
        self.mark(car.laps + 1, car.current_invalid)
        if car.laps > 0 and car.last_ms is not None:
            self.mark(car.laps, car.last_invalid)
