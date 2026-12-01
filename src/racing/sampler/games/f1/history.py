"""F1 Session History packets (id 11): each car's best lap and best sectors.

The game sends one car's history per packet, cycling through the field, so the bests are kept
per car (``BestTimes``) and cleared when a new session starts. Layout (F1 25 and the 2026 season
pack alike): the header, seven uint8s, then 100 laps of ``LapHistoryData`` (sector times split
into milliseconds and whole minutes), then the tyre stints.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

HEADER_SIZE = 29  # F1_HEADER_STRUCT.size (f1_25 imports this module, so it is not imported here)
_SUMMARY = struct.Struct("<7B")  # car, laps, stints, best lap's lap, best S1's lap, best S2's lap, best S3's lap
_LAP = struct.Struct("<IHBHBHBB")  # lap ms, S1 ms+min, S2 ms+min, S3 ms+min, valid flags
MAX_LAPS = 100
PACKET_SIZE = HEADER_SIZE + _SUMMARY.size + MAX_LAPS * _LAP.size + 8 * 3  # 1460

Sectors = tuple[int | None, int | None, int | None]


@dataclass(frozen=True)
class CarBests:
    car_index: int
    best_lap_ms: int | None
    best_sectors_ms: Sectors


def parse_session_history(payload: bytes) -> CarBests:
    """One car's best lap and sectors, read from the laps the packet names as the bests."""
    if len(payload) < HEADER_SIZE + _SUMMARY.size:
        raise ValueError(f"Session history packet too short ({len(payload)} bytes)")
    car, num_laps, _stints, best_lap, *best_sector_laps = _SUMMARY.unpack_from(payload, HEADER_SIZE)
    laps_in_packet = min(num_laps, MAX_LAPS, (len(payload) - HEADER_SIZE - _SUMMARY.size) // _LAP.size)

    def lap(number: int) -> tuple[int, ...] | None:
        if not 1 <= number <= laps_in_packet:
            return None
        return _LAP.unpack_from(payload, HEADER_SIZE + _SUMMARY.size + (number - 1) * _LAP.size)

    def ms(value: int) -> int | None:
        return value or None  # 0: not set yet

    best = lap(best_lap)
    sectors = []
    for i, number in enumerate(best_sector_laps):
        row = lap(number)
        sectors.append(ms(row[2 + 2 * i] * 60_000 + row[1 + 2 * i]) if row else None)
    return CarBests(car, ms(best[0]) if best else None, (sectors[0], sectors[1], sectors[2]))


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
