"""Each F1 car's best lap and sectors, from the Session History packets (id 11).

The game sends one car's history per packet, cycling through the field, so the bests are kept
per car and cleared when a new session starts. The spec parses the packets
(``F125Spec.parse_session_history_packet``).
"""

from __future__ import annotations

from dataclasses import dataclass

Sectors = tuple[int | None, int | None, int | None]


@dataclass(frozen=True)
class CarBests:
    car_index: int
    best_lap_ms: int | None
    best_sectors_ms: Sectors


class BestTimes:
    """Each car's latest bests, for the session the packets belong to."""

    def __init__(self) -> None:
        self._session: int | None = None
        self._cars: dict[int, CarBests] = {}

    def record(self, session_uid: int, bests: CarBests) -> None:
        if session_uid != self._session:
            self._session = session_uid
            self._cars = {}
        self._cars[bests.car_index] = bests

    def get(self, car_index: int) -> CarBests | None:
        return self._cars.get(car_index)
