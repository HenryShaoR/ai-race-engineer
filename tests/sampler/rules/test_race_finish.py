"""race_finished waits for the player to cross the line."""

from __future__ import annotations

import unittest

from racing.common.canonical import (
    CanonicalFrame,
    NativeCode,
    NativeEvent,
    OwnCarState,
    RewindInfo,
    SessionState,
    SessionType,
)
from racing.common.db import apply_migrations, connect_db
from racing.sampler.context import ContextTracker
from racing.sampler.rules.laps import LapRule
from racing.sampler.sinks.base import WriteBatch
from racing.sampler.sinks.events import EventSink


class RaceFinishTests(unittest.TestCase):
    def test_race_finished_deferred_until_finish_line_and_cleared_by_rewind(self) -> None:
        conn = connect_db(":memory:")
        apply_migrations(conn)
        try:
            sink = EventSink(rules=[LapRule()])
            tracker = ContextTracker()
            sess = SessionState(
                game_id="f1_25",
                session_uid="defer-chqf-1",
                session_type=SessionType.RACE,
                total_laps=5,
            )

            def _run_frame(frame: CanonicalFrame) -> list[str]:
                ctx = tracker.update(frame, session_id=1)
                batch = WriteBatch()
                sink.on_frame(frame, ctx, batch)
                return [
                    args[1]
                    for sql, args in batch.statements
                    if "INSERT INTO events" in sql
                ]

            # Start final lap 5
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=100.0,
                        game_time_s=100.0,
                        session=sess,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=1000, position=1),
                    )
                ),
                [],
            )
            # Early CHQF mid-lap at gt=180.0 -> deferred (no race_finished emitted yet)
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=180.0,
                        game_time_s=180.0,
                        session=sess,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=81000, position=1),
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=180.0)],
                    )
                ),
                [],
            )
            # Rewind BEFORE gt=180.0 clears pending CHQF finish
            fb_types = _run_frame(
                CanonicalFrame(
                    timestamp_s=182.0,
                    game_time_s=172.0,
                    session=sess,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=73000, position=1),
                    rewind=RewindInfo(from_game_time_s=180.0, to_game_time_s=172.0),
                )
            )
            self.assertEqual(fb_types, ["flashback"])

            # After the rewind cleared CHQF, the pending finish is gone, so no race_finished is emitted
            lap_only = _run_frame(
                CanonicalFrame(
                    timestamp_s=188.0,
                    game_time_s=188.0,
                    session=sess,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=88500, current_lap_time_ms=100, position=1),
                )
            )
            self.assertNotIn("race_finished", lap_only)

            # Now test deferred CHQF followed by crossing the line in a fresh session
            sess2 = SessionState(
                game_id="f1_25",
                session_uid="defer-chqf-2",
                session_type=SessionType.RACE,
                total_laps=5,
            )
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=200.0,
                        game_time_s=200.0,
                        session=sess2,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=87000, current_lap_time_ms=5000, position=1),
                    )
                ),
                [],
            )
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=270.0,
                        game_time_s=270.0,
                        session=sess2,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=87000, current_lap_time_ms=75000, position=1),
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=270.0)],
                    )
                ),
                [],
            )
            # Cross finish line at gt=277.0 -> both lap_completed(is_final_lap) and race_finished emit on this tick
            finish_types = _run_frame(
                CanonicalFrame(
                    timestamp_s=277.0,
                    game_time_s=277.0,
                    session=sess2,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=86500, current_lap_time_ms=200, position=1),
                )
            )
            self.assertEqual(set(finish_types), {"lap_completed", "race_finished"})
        finally:
            conn.close()
