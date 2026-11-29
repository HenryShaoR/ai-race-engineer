"""PitStopSink: each car's pit-lane visit, its stationary time, and what is not a pit stop."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, DriverStanding, OwnCarState, StandingsState
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import WriteBatch
from racing.sampler.sinks.pit_stops import PitStopSink


def _frame(t: float, *cars: tuple[int, bool, float], speed: float = 80.0) -> CanonicalFrame:
    entries = [DriverStanding(car_index=i, driver_name=None, position=i + 1, current_lap=5, lap_distance_m=d,
                              in_pits=pits) for i, pits, d in cars]
    return CanonicalFrame(timestamp_s=t, game_time_s=t, own_car=OwnCarState(speed_kph=speed),
                          standings=StandingsState(player_car_index=0, entries=entries))


def _rows(batch: WriteBatch) -> list[tuple]:
    return [p for sql, p in batch.statements if sql.lstrip().startswith("INSERT")]


def test_records_a_visit_with_its_stationary_time() -> None:
    sink, batch, ctx = PitStopSink(), WriteBatch(), FrameContext(session_id=1)
    sink.on_frame(_frame(0.0, (0, False, 5000.0), (1, False, 4000.0)), ctx, batch)
    sink.on_frame(_frame(1.0, (0, True, 5100.0), (1, False, 4050.0)), ctx, batch)  # player enters
    sink.on_frame(_frame(2.0, (0, True, 5200.0), (1, False, 4100.0)), ctx, batch)
    for t in (3.0, 4.0, 5.0):  # in the box (the game freezes the distance anyway)
        sink.on_frame(_frame(t, (0, True, 5100.0), (1, False, 4100.0 + t), speed=0.0), ctx, batch)
    sink.on_frame(_frame(6.0, (0, True, 5100.0), (1, False, 4200.0)), ctx, batch)
    sink.on_frame(_frame(7.0, (0, False, 100.0), (1, False, 4300.0)), ctx, batch)  # out, past the line
    (row,) = _rows(batch)
    assert row[1:4] == (0, 1, 5)  # car, is_player, lap
    assert row[4:6] == (1.0, 7.0)
    assert row[7:10] == (5100.0, 100.0, 3.0)  # entry/exit distance, 3 s standing still


def test_a_car_in_the_pits_when_first_seen_is_not_a_stop() -> None:
    sink, batch, ctx = PitStopSink(), WriteBatch(), FrameContext(session_id=1)
    sink.on_frame(_frame(0.0, (1, True, 0.0)), ctx, batch)  # in the garage at the start
    sink.on_frame(_frame(1.0, (1, False, 50.0)), ctx, batch)
    sink.on_frame(_frame(2.0, (1, True, 3000.0)), ctx, batch)  # a real stop later
    sink.on_frame(_frame(3.0, (1, False, 3200.0)), ctx, batch)
    rows = _rows(batch)
    assert len(rows) == 1 and rows[0][2] == 0 and rows[0][4] == 2.0
    assert rows[0][9] is None  # another car: its stationary time is unknown


def test_a_flashback_deletes_stops_after_it() -> None:
    sink, batch = PitStopSink(), WriteBatch()
    rewind = FrameContext(session_id=1, rewound=True, rewind_to_game_time_s=4.0)
    sink.on_frame(_frame(10.0, (0, False, 1.0)), rewind, batch)
    assert [p for sql, p in batch.statements if sql.startswith("DELETE")] == [(1, 4.0)]
