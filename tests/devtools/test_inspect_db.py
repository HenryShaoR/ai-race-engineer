"""racing-inspect-db."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.devtools.inspect_db import main as inspect_db_cli
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    classify_f1_packet,
)
from racing.sampler.sampler import Sampler
from tests.support.f1_packets import F1_25_PACKETS, sample_f1_packets


class InspectDbTests(unittest.TestCase):
    def test_inspect_database_filters_by_session_id_and_cli_prints_session_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "multi_session.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                ts_now = 1700000300.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: ts_now)

                # Session 1
                for ts, lap, last_ms, send_chqf in [
                    (1700000300.0, 1, 0, False),
                    (1700000301.0, 2, 81000, True),
                ]:
                    ts_now = ts
                    for payload in sample_f1_packets(session_uid=101, lap=lap, last_lap_ms=last_ms).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                sid1 = sampler.session_id

                # Session 2
                for ts, lap, last_ms, send_chqf in [
                    (1700000400.0, 1, 0, False),
                    (1700000401.0, 2, 79500, True),
                ]:
                    ts_now = ts
                    for payload in sample_f1_packets(session_uid=202, lap=lap, last_lap_ms=last_ms).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                sid2 = sampler.session_id
            finally:
                buf.close()
                conn.close()

            self.assertIsNotNone(sid1)
            self.assertIsNotNone(sid2)
            self.assertNotEqual(sid1, sid2)

            s2_summary = inspect_database(db_path, session_id=sid2)
            self.assertEqual([s["id"] for s in s2_summary["sessions"]], [sid2])
            self.assertTrue(all(d["session_id"] == sid2 for d in s2_summary["current_domains"]))
            self.assertEqual(len(s2_summary["laps"]), 1)
            self.assertEqual(s2_summary["laps"][0]["session_id"], sid2)
            self.assertEqual(s2_summary["laps"][0]["lap_time_ms"], 79500)
            self.assertGreaterEqual(len(s2_summary["events"]), 1)
            self.assertTrue(all(ev["session_id"] == sid2 for ev in s2_summary["events"]))
            self.assertEqual(s2_summary["sample_count"], 2)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inspect_db_cli([str(db_path), "--session-id", str(sid2)])
            self.assertEqual(rc, 0)
            stdout_text = out.getvalue()
            self.assertIn(f"[session={sid2}] lap=1 time_ms=79500", stdout_text)
            self.assertIn(f"[session={sid2}] race_finished", stdout_text)
            self.assertNotIn(f"[session={sid1}]", stdout_text)
