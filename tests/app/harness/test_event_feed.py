"""EventFeed: the cursor, expiry and telemetry-lost heartbeats."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    FlagsState,
    FlagType,
    OwnCarState,
    Provenance,
)
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class EventFeedTests(unittest.TestCase):
    def test_cursor_starts_at_latest_expiry_filtering_and_heartbeat_telemetry_lost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                sid = seed_synthetic_session(
                    conn,
                    capabilities={"flags.flag": Provenance.NATIVE, "flags.safety_car": Provenance.NATIVE},
                    started_at=100.0,
                    updated_at=100.0,
                    own_car=OwnCarState(current_lap=3),
                    flags=FlagsState(flag=FlagType.YELLOW),
                )
                # Pre-existing event before EventFeed starts must NOT be replayed
                with conn:
                    conn.execute(
                        """
                        INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, payload)
                        VALUES (?, 'yellow_flag', 2, 2, 95.0, 110.0, '{"flag":"yellow"}')
                        """,
                        (sid,),
                    )

                clock = FakeClock(initial=101.0)
                with LocalHarness.from_db(
                    conn,
                    clock=clock,
                    stale_threshold_s=5.0,
                    heartbeat_timeout_s=5.0,
                ) as harness:
                    self.assertEqual(harness.poll_events(), [])

                    # Insert one expired yellow and one active safety_car
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, payload)
                            VALUES (?, 'yellow_flag', 2, 3, 99.0, 100.5, '{"flag":"yellow"}'),
                                   (?, 'safety_car', 2, 3, 101.0, 130.0, '{"status":"sc","active":true}')
                            """,
                            (sid, sid),
                        )
                    polled = harness.poll_events()
                    self.assertEqual([e.type for e in polled], ["safety_car"])
                    self.assertTrue(polled[0].critical)

                    # get_recent_events ignores expiry and subscriptions
                    recent = harness.call("get_recent_events", {"n": 5})
                    self.assertTrue(recent.available)
                    assert recent.data is not None
                    self.assertEqual(recent.data["count"], 3)

                    # Advance clock past heartbeat timeout -> telemetry_lost emitted once
                    clock.advance(6.0)  # now=107.0, hb=100.0 (age=7.0 > 5.0)
                    lost_events = harness.poll_events()
                    self.assertEqual([e.type for e in lost_events], ["telemetry_lost"])
                    self.assertEqual(harness.poll_events(), [])

                    fuel_res = harness.call("get_capabilities")
                    self.assertTrue(fuel_res.available)
                    assert fuel_res.data is not None
                    self.assertTrue(fuel_res.data["telemetry"]["telemetry_stale"])
                    self.assertGreater(fuel_res.data["telemetry"]["heartbeat_age_s"], 5.0)

                    # Heartbeat recovers -> next stall can re-emit
                    with conn:
                        conn.execute(
                            "UPDATE heartbeat SET updated_at = ?, status = 'running' WHERE id = 1",
                            (107.0,),
                        )
                    self.assertEqual(harness.poll_events(), [])
                    clock.advance(6.0)
                    recovered_then_lost = harness.poll_events()
                    self.assertEqual([e.type for e in recovered_then_lost], ["telemetry_lost"])
            finally:
                conn.close()
