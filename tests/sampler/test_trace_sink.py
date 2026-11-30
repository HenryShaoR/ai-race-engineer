"""TraceSink: a 10 Hz row of the player's driving, with status bits and flashback truncation."""

from __future__ import annotations

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    OwnCarState,
    SafetyCarStatus,
)
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import WriteBatch
from racing.sampler.sinks.traces import DRS_OPEN, IN_PITS, OVERTAKE, SAFETY_CAR, YELLOW, TraceSink, status_bits


def _frame(t: float, **car: object) -> CanonicalFrame:
    return CanonicalFrame(timestamp_s=t, game_time_s=t, own_car=OwnCarState(
        current_lap=2, lap_distance_m=100.0 * t, speed_kph=200.0, throttle_pct=100.0, brake_pct=0.0, gear=6, **car))


def _rows(batch: WriteBatch) -> list[tuple]:
    return [params for sql, params in batch.statements if sql.lstrip().startswith("INSERT")]


def test_writes_at_most_ten_rows_a_second() -> None:
    sink, batch = TraceSink(), WriteBatch()
    for i in range(20):  # 20 Hz for one second
        sink.on_frame(_frame(i * 0.05), FrameContext(session_id=1), batch)
    rows = _rows(batch)
    assert len(rows) == 10
    assert rows[0][5:9] == (200.0, 100.0, 0.0, 6)  # speed, throttle, brake, gear


def test_status_bits() -> None:
    frame = _frame(1.0, drs_active=True, in_pits=False, pit_limiter=True)
    frame.flags = FlagsState(flag=FlagType.NONE, safety_car=SafetyCarStatus.VIRTUAL,
                             sector_flags=(FlagType.GREEN, FlagType.YELLOW, FlagType.GREEN))
    assert status_bits(frame) == DRS_OPEN | IN_PITS | YELLOW | SAFETY_CAR
    assert status_bits(_frame(1.0)) == 0
    assert status_bits(_frame(1.0, ers_deploy_mode="overtake")) == OVERTAKE


def test_a_flashback_deletes_the_rows_after_it_and_restarts_the_cadence() -> None:
    sink, batch = TraceSink(), WriteBatch()
    sink.on_frame(_frame(5.0), FrameContext(session_id=1), batch)
    sink.on_frame(_frame(5.01), FrameContext(session_id=1, rewound=True, rewind_to_game_time_s=3.0), batch)
    deletes = [params for sql, params in batch.statements if sql.startswith("DELETE")]
    assert deletes == [(1, 3.0)]
    assert len(_rows(batch)) == 2  # the frame right after the rewind is written at once


def test_no_session_or_no_car_writes_nothing() -> None:
    sink, batch = TraceSink(), WriteBatch()
    sink.on_frame(_frame(1.0), FrameContext(session_id=None), batch)
    sink.on_frame(CanonicalFrame(timestamp_s=2.0), FrameContext(session_id=1), batch)
    assert batch.statements == []
