"""PitStopSink: each car's pit-lane visits, from the standings.

A visit runs from the frame a car is first seen in the pits to the frame it is out again. For the
player, time under 1 km/h counts as stationary (in the box); other cars send no speed (and games
freeze their lap distance in the pit lane), so theirs is unknown. A car already in
the pits when it first appears (a garage at the start of a session) is not recorded: that is no
pit stop. Rows after a rewind (F1 flashback) are deleted.
"""

from __future__ import annotations

from dataclasses import dataclass

from racing.common.canonical import CanonicalFrame, DriverStanding
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch

# The player's speed below which the car counts as standing still.
STILL_KPH = 1.0

INSERT_PIT_STOP = """
    INSERT INTO pit_stops (session_id, car_index, is_player, lap, entered_at, exited_at, entered_game_time_s,
                           entry_distance_m, exit_distance_m, stationary_s)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


@dataclass
class _Visit:
    entered_at: float
    entered_game_time_s: float | None
    lap: int
    entry_distance_m: float | None
    last_at: float
    stationary_s: float | None = 0.0
    from_start: bool = False  # already in the pits when first seen: not recorded


class PitStopSink(Sink):
    def __init__(self) -> None:
        self._open: dict[int, _Visit] = {}
        self._seen: set[int] = set()

    def on_frame(self, frame: CanonicalFrame, ctx: FrameContext, batch: WriteBatch) -> None:
        if ctx.session_id is None:
            return
        if ctx.session_changed or ctx.rewound:
            self._open.clear()
            self._seen.clear()
            if ctx.rewound and ctx.rewind_to_game_time_s is not None:
                batch.add("DELETE FROM pit_stops WHERE session_id = ? AND entered_game_time_s > ?",
                          (ctx.session_id, ctx.rewind_to_game_time_s))
        standings = frame.standings
        if standings is None:
            return
        present = set()
        for entry in standings.entries:
            present.add(entry.car_index)
            self._track(entry, frame, ctx.session_id, standings.player_car_index, batch)
        for gone in set(self._open) - present:
            del self._open[gone]

    def _track(self, entry: DriverStanding, frame: CanonicalFrame, session_id: int, player: int | None,
               batch: WriteBatch) -> None:
        now, car = frame.timestamp_s, entry.car_index
        first_sight = car not in self._seen
        self._seen.add(car)
        visit = self._open.get(car)
        speed = frame.own_car.speed_kph if car == player and frame.own_car is not None else None
        if entry.in_pits and visit is None:
            self._open[car] = _Visit(now, frame.game_time_s, entry.current_lap, entry.lap_distance_m, now,
                                     stationary_s=0.0 if speed is not None else None, from_start=first_sight)
        elif entry.in_pits and visit is not None:
            if visit.stationary_s is not None and speed is not None and speed < STILL_KPH:
                visit.stationary_s += now - visit.last_at
            visit.last_at = now
        elif visit is not None:
            del self._open[car]
            if not visit.from_start:
                batch.add(INSERT_PIT_STOP, (
                    session_id, car, int(car == player), visit.lap, visit.entered_at, now,
                    visit.entered_game_time_s, visit.entry_distance_m, entry.lap_distance_m,
                    round(visit.stationary_s, 3) if visit.stationary_s is not None else None,
                ))
