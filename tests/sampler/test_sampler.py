"""Sampler: sinks, sessions across restarts, idle ticks, rewinds and the game clock."""

from __future__ import annotations

import contextlib
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.devtools.inspect_db import main as inspect_db_cli
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    F1_26_SPEC,
    F1_HEADER_STRUCT,
    classify_f1_packet,
    parse_f1_header,
)
from racing.sampler.main import main as sampler_cli
from racing.sampler.registry import default_registry
from racing.sampler.rules.flags import FlagRule
from racing.sampler.rules.fuel import FuelRule
from racing.sampler.sampler import Sampler
from racing.sampler.sinks.base import Sink, WriteBatch
from racing.sampler.sinks.current_state import CurrentStateSink
from racing.sampler.sinks.events import EventSink
from racing.sampler.sinks.laps import LapSink
from racing.sampler.sinks.samples import SampleSink
from tests.support.f1_packets import F1_25_PACKETS, F1_26_PACKETS, sample_f1_packets


class SamplerTests(unittest.TestCase):
    def test_bad_sink_does_not_halt_sampler_and_replay_to_db_works(self) -> None:
        class FailingSink(Sink):
            def on_frame(self, frame, ctx, batch: WriteBatch) -> None:
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "f1_race.rec"
            db_path = Path(tmp) / "telemetry.db"

            # Build multi-lap recording fixture with yellow->green transition, low fuel, lap transition, and CHQF
            with RecordingWriter(rec_path, game_id="f1", transport="udp", created_at=1700000000.0) as w:
                seq = 0
                steps = [
                    (0.0, dict(lap=1, sector=0, s1_ms=0, s2_ms=0, last_lap_ms=0, fuel_kg=45.0, fuel_rem_laps=0.5, fia_flag=0)),
                    (0.6, dict(lap=1, sector=1, s1_ms=28100, s2_ms=0, last_lap_ms=0, fuel_kg=43.8, fuel_rem_laps=-0.2, fia_flag=3)),
                    (1.2, dict(lap=1, sector=2, s1_ms=28100, s2_ms=31200, last_lap_ms=0, fuel_kg=42.6, fuel_rem_laps=-0.3, fia_flag=3)),
                    (1.8, dict(lap=2, sector=0, s1_ms=0, s2_ms=0, last_lap_ms=85400, fuel_kg=41.5, fuel_rem_laps=-0.4, fia_flag=1)),
                    (2.4, dict(lap=2, sector=1, s1_ms=27900, s2_ms=0, last_lap_ms=85400, fuel_kg=40.3, fuel_rem_laps=-0.6, fia_flag=1)),
                    (3.0, dict(lap=2, sector=2, s1_ms=27900, s2_ms=31100, last_lap_ms=83900, fuel_kg=39.2, fuel_rem_laps=-0.8, fia_flag=1)),
                ]
                for ts, params in steps:
                    pkts = sample_f1_packets(**params)
                    for ch, payload in pkts.items():
                        seq += 1
                        w.write_slot(ch, payload, ts, seq)
                    if ts == 2.4:
                        seq += 1
                        w.write_event("f1.event", F1_25_PACKETS.pack_event_packet("CHQF"), 2.4, seq)

            conn = connect_db(db_path)
            apply_migrations(conn)
            registry = default_registry()
            profile = registry.get("f1")

            buf = ReplayBuffer(rec_path, speed=0.0)
            sinks = [
                FailingSink(),
                CurrentStateSink(min_interval_s=0.0),
                SampleSink(min_interval_s=0.5),
                LapSink(),
                EventSink(rules=[FlagRule(debounce_samples=2, clear_hold_s=0.0), FuelRule(debounce_samples=2)]),
            ]
            sampler = Sampler(buffer=buf, decoder=profile.build_decoder(), conn=conn, sinks=sinks)

            # Step through each of the 6 ticks (one record per packet + 1 event on tick 5)
            slots = len(sample_f1_packets())
            with buf:
                for step_idx in range(6):
                    count = slots + 1 if step_idx == 4 else slots
                    buf.step(count)
                    sampler.tick()
            sampler.close(ended_at=3.1)
            conn.close()

            summary = inspect_database(db_path)
            self.assertEqual(len(summary["sessions"]), 1)
            self.assertEqual(summary["sessions"][0]["track"], "Monza")
            self.assertEqual(summary["heartbeat"]["status"], "stopped")
            self.assertEqual(len(summary["current_domains"]), 7)
            self.assertEqual(len(summary["laps"]), 2)
            self.assertEqual(summary["laps"][0]["lap_number"], 1)
            self.assertEqual(summary["laps"][0]["lap_time_ms"], 85400)
            self.assertEqual(summary["laps"][0]["sector1_ms"], 28100)
            self.assertEqual(summary["laps"][0]["sector2_ms"], 31200)
            self.assertEqual(summary["laps"][0]["sector3_ms"], 85400 - 28100 - 31200)
            self.assertGreaterEqual(summary["sample_count"], 4)

            events_by_type = {}
            for ev in summary["events"]:
                events_by_type.setdefault(ev["type"], []).append(ev)
            self.assertIn("yellow_flag", events_by_type)
            self.assertIn("green_flag", events_by_type)
            self.assertIn("low_fuel", events_by_type)
            self.assertIn("race_finished", events_by_type)
            # Yellow flag valid_until was truncated by green_flag at ts=2.4 (or when green triggered)
            yellow_ev = events_by_type["yellow_flag"][0]
            green_ev = events_by_type["green_flag"][0]
            self.assertAlmostEqual(yellow_ev["valid_until"], green_ev["created_at"], places=3)

            self.assertEqual(inspect_db_cli([str(db_path), "--json"]), 0)

            # Verify CLI runner end-to-end against replay fixture into a fresh DB
            cli_db = Path(tmp) / "cli_replay.db"
            cli_cfg = Path(tmp) / "sampler_cli.yaml"
            cli_cfg.write_text(
                f'db:\n  path: "{cli_db.as_posix()}"\nsampler:\n  game_id: f1\n',
                encoding="utf-8",
            )
            with mock.patch("racing.common.config.CONFIG_PATH", cli_cfg):
                self.assertEqual(
                    sampler_cli(["--replay", str(rec_path), "--speed", "0"]),
                    0,
                )
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    sampler_cli(["--config", str(cli_cfg)])
            cli_summary = inspect_database(cli_db)
            self.assertEqual(len(cli_summary["sessions"]), 1)
            self.assertGreaterEqual(len(cli_summary["events"]), 1)

    def test_sampler_restart_resumes_existing_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "resume.db"
            conn = connect_db(db_path)
            apply_migrations(conn)

            # First sampler process runs ticks 1-2 for session_uid=777 and stops cleanly
            buf1 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf1.open()
            for payload in sample_f1_packets(session_uid=777, lap=3, speed_kph=280).values():
                buf1.ingest_datagram(payload, timestamp_s=10.0)
            s1 = Sampler(buffer=buf1, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s1.tick()
            first_id = s1.session_id
            s1.close(ended_at=11.0)
            buf1.close()

            # Second sampler process restarts mid-race with same session_uid=777
            buf2 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf2.open()
            for payload in sample_f1_packets(session_uid=777, lap=4, speed_kph=305).values():
                buf2.ingest_datagram(payload, timestamp_s=12.0)
            s2 = Sampler(buffer=buf2, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s2.tick()
            self.assertEqual(s2.session_id, first_id)
            for payload in sample_f1_packets(session_uid=777, lap=5, last_lap_ms=83200, speed_kph=310).values():
                buf2.ingest_datagram(payload, timestamp_s=12.5)
            s2.tick()
            buf2.close()

            # Third sampler process receives telemetry before PacketSessionData (NULL placeholder -> merge)
            buf3 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf3.open()
            pkts3 = sample_f1_packets(session_uid=777, lap=4, speed_kph=315)
            buf3.ingest_datagram(pkts3["f1.car_telemetry"], timestamp_s=13.0)
            s3 = Sampler(buffer=buf3, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s3.tick()
            self.assertNotEqual(s3.session_id, first_id)
            # The agent decides about an event while the placeholder is active: that row must move too.
            SqliteAgentStateRepository(conn).add_decision(
                session_id=s3.session_id, event_id=None, event_type="lap_completed", lap=4, created_at=13.2,
                action="drop", reason="duplicate",
            )
            buf3.ingest_datagram(pkts3["f1.session"], timestamp_s=13.5)
            s3.tick()
            self.assertEqual(s3.session_id, first_id)
            self.assertEqual(len(SqliteAgentStateRepository(conn).recent_decisions(first_id)), 1)
            buf3.close()
            conn.close()

            summary = inspect_database(db_path)
            self.assertEqual(len(summary["sessions"]), 1)
            self.assertIsNone(summary["sessions"][0]["ended_at"])
            self.assertEqual(len(summary["laps"]), 1)
            self.assertGreaterEqual(summary["sample_count"], 3)

    def test_idle_sampler_ticks_do_not_create_empty_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "idle.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000123.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: now)
                idle1 = sampler.tick()
                idle2 = sampler.tick()
                self.assertEqual(idle1.timestamp_s, now)
                self.assertEqual(idle2.timestamp_s, now)

                mid_summary = inspect_database(db_path)
                self.assertEqual(mid_summary["sessions"], [])
                self.assertIsNotNone(mid_summary["heartbeat"])
                self.assertEqual(mid_summary["heartbeat"]["status"], "waiting")
                self.assertEqual(mid_summary["heartbeat"]["updated_at"], now)

                now = 1700000124.0
                for payload in sample_f1_packets(session_uid=555, lap=1).values():
                    buf.ingest_datagram(payload, timestamp_s=now)
                sampler.tick()

                active_summary = inspect_database(db_path)
                self.assertEqual(len(active_summary["sessions"]), 1)
                self.assertEqual(active_summary["sessions"][0]["session_uid"], "555")
                self.assertEqual(active_summary["heartbeat"]["status"], "running")
            finally:
                buf.close()
                conn.close()

    def test_rewind_across_lap_boundary_truncates_future_and_rerecords_lap(self) -> None:
        def _patch_hdr(
            payload: bytes,
            *,
            session_time: float,
            frame_identifier: int,
            overall_frame_identifier: int,
        ) -> bytes:
            hdr = parse_f1_header(payload)
            return (
                F1_HEADER_STRUCT.pack(
                    hdr.packet_format,
                    hdr.game_year,
                    hdr.game_major,
                    hdr.game_minor,
                    hdr.packet_version,
                    hdr.packet_id,
                    hdr.session_uid,
                    float(session_time),
                    int(frame_identifier),
                    int(overall_frame_identifier),
                    hdr.player_car_index,
                    hdr.secondary_player_car_index,
                )
                + payload[F1_HEADER_STRUCT.size :]
            )

        def _f1_26_tick_packets(
            *,
            session_uid: int,
            session_time: float,
            frame_id: int,
            overall_id: int,
            lap: int,
            last_lap_ms: int,
            sector: int = 0,
            s1_ms: int = 0,
            s2_ms: int = 0,
            fuel_kg: float = 11.0,
            fuel_rem_laps: float = 6.0,
            fl_wing: int = 0,
        ) -> dict[str, bytes]:
            raw = {
                "f1.session": F1_26_PACKETS.pack_session_packet(
                    session_uid=session_uid,
                    track_id=21,
                    session_type=15,
                    total_laps=5,
                    track_length_m=4909,
                ),
                "f1.lap_data": F1_26_PACKETS.pack_lap_data_packet(
                    session_uid=session_uid,
                    cars={
                        0: {
                            "position": 1,
                            "current_lap": lap,
                            "last_lap_ms": last_lap_ms,
                            "sector": sector,
                            "sector1_ms": s1_ms,
                            "sector2_ms": s2_ms,
                            "lap_distance_m": 2500.0,
                        }
                    },
                ),
                "f1.car_telemetry": F1_26_PACKETS.pack_car_telemetry_packet(
                    session_uid=session_uid,
                    cars={0: {"speed_kph": 280, "gear": 7, "rpm": 11500}},
                ),
                "f1.car_status": F1_26_PACKETS.pack_car_status_packet(
                    session_uid=session_uid,
                    cars={
                        0: {
                            "fuel_in_tank_kg": fuel_kg,
                            "fuel_capacity_kg": 110.0,
                            "fuel_remaining_laps": fuel_rem_laps,
                            "actual_compound": 16,
                            "visual_compound": 16,
                        }
                    },
                ),
                "f1.car_damage": F1_26_PACKETS.pack_car_damage_packet(
                    session_uid=session_uid,
                    cars={0: {"fl_wing_damage": fl_wing, "fr_wing_damage": 0}},
                ),
            }
            return {
                ch: _patch_hdr(
                    payload,
                    session_time=session_time,
                    frame_identifier=frame_id,
                    overall_frame_identifier=overall_id,
                )
                for ch, payload in raw.items()
            }

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rewind.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000600.0
                sampler = Sampler(
                    buffer=buf,
                    decoder=F1_26_SPEC.build_decoder(),
                    conn=conn,
                    sinks=[
                        CurrentStateSink(min_interval_s=0.0),
                        SampleSink(min_interval_s=0.0),
                        LapSink(),
                        EventSink(rules=[FlagRule(debounce_samples=1), FuelRule(debounce_samples=1)]),
                    ],
                    clock=lambda: now,
                )

                # Tick 1: Lap 1 S3
                now = 1700000600.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=75.0,
                    frame_id=4800,
                    overall_id=4800,
                    lap=1,
                    sector=2,
                    s1_ms=29021,
                    s2_ms=27861,
                    last_lap_ms=0,
                    fuel_kg=11.0,
                    fuel_rem_laps=0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                # Tick 2: Cross finish line into Lap 2 (abandoned lap time 84708)
                now = 1700000610.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=84.7,
                    frame_id=5318,
                    overall_id=5318,
                    lap=2,
                    sector=0,
                    last_lap_ms=84708,
                    fuel_kg=10.85,
                    fuel_rem_laps=-0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                # Tick 3: Front wing damage + PENA event on abandoned Lap 2
                now = 1700000611.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=85.5,
                    frame_id=5370,
                    overall_id=5370,
                    lap=2,
                    sector=0,
                    last_lap_ms=84708,
                    fuel_kg=10.80,
                    fuel_rem_laps=-0.3,
                    fl_wing=100,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                pena_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet(
                        "PENA",
                        struct.pack("<BBBBBBB", 5, 27, 0, 255, 5, 2, 0),
                        session_uid=5555,
                    ),
                    session_time=85.5,
                    frame_identifier=5370,
                    overall_frame_identifier=5370,
                )
                buf.ingest_datagram(pena_pkt, timestamp_s=now)
                sampler.tick()

                pre_summary = inspect_database(db_path)
                self.assertEqual(len(pre_summary["laps"]), 1)
                self.assertEqual(pre_summary["laps"][0]["lap_time_ms"], 84708)
                self.assertTrue(any(ev["type"] == "penalty_issued" for ev in pre_summary["events"]))

                # Tick 4: FLBK event + BUTN countdown event (no slot updates yet)
                now = 1700000612.0
                flbk_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet(
                        "FLBK",
                        struct.pack("<If", 5032, 79.924),
                        session_uid=5555,
                    ),
                    session_time=85.6,
                    frame_identifier=5376,
                    overall_frame_identifier=5376,
                )
                butn_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet("BUTN", session_uid=5555),
                    session_time=85.6,
                    frame_identifier=5032,
                    overall_frame_identifier=5376,
                )
                buf.ingest_datagram(flbk_pkt, timestamp_s=now)
                buf.ingest_datagram(butn_pkt, timestamp_s=now)
                sampler.tick()

                # Tick 5: Resumed post-rewind slot burst at st=79.992 (keep telemetry stale to verify stale-slot guard)
                now = 1700000614.0
                rewound_pkts = _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=79.992,
                    frame_id=5032,
                    overall_id=5377,
                    lap=1,
                    sector=2,
                    s1_ms=29021,
                    s2_ms=27861,
                    last_lap_ms=0,
                    fuel_kg=10.99,
                    fuel_rem_laps=0.1,
                    fl_wing=0,
                )
                for ch, p in rewound_pkts.items():
                    if ch != "f1.car_telemetry":
                        buf.ingest_datagram(p, timestamp_s=now)
                rewound_frame = sampler.tick()

                self.assertIsNotNone(rewound_frame.rewind)
                assert rewound_frame.rewind is not None
                self.assertEqual(rewound_frame.rewind.source, "native_event")
                self.assertAlmostEqual(rewound_frame.rewind.to_game_time_s, 79.992, places=3)
                assert rewound_frame.own_car is not None
                self.assertEqual(rewound_frame.own_car.current_lap, 1)
                self.assertEqual(rewound_frame.own_car.wing_damage_fl_pct, 0.0)
                # Stale pre-rewind f1.car_telemetry (ovr=5370 < 5377) was excluded
                self.assertIsNone(rewound_frame.own_car.speed_kph)

                mid_summary = inspect_database(db_path)
                self.assertEqual(mid_summary["laps"], [])
                self.assertFalse(any(ev["type"] == "penalty_issued" for ev in mid_summary["events"]))
                self.assertFalse(any(ev["type"] == "low_fuel" for ev in mid_summary["events"]))
                self.assertTrue(any(ev["type"] == "flashback" for ev in mid_summary["events"]))
                max_sample_gt = conn.execute("SELECT MAX(game_time_s) FROM samples").fetchone()[0]
                self.assertAlmostEqual(max_sample_gt, 79.992, places=3)

                # Tick 6: Drive across finish line again with new Lap 1 time 84463 and re-trigger low_fuel
                now = 1700000619.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=84.48,
                    frame_id=5291,
                    overall_id=5600,
                    lap=2,
                    sector=0,
                    last_lap_ms=84463,
                    fuel_kg=10.82,
                    fuel_rem_laps=-0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                end_summary = inspect_database(db_path)
                self.assertEqual(len(end_summary["laps"]), 1)
                lap1 = end_summary["laps"][0]
                self.assertEqual(lap1["lap_number"], 1)
                self.assertEqual(lap1["lap_time_ms"], 84463)
                self.assertEqual(lap1["sector1_ms"], 29021)
                self.assertEqual(lap1["sector2_ms"], 27861)
                self.assertEqual(lap1["sector3_ms"], 84463 - 29021 - 27861)
                self.assertAlmostEqual(lap1["completed_game_time_s"], 84.48, places=2)
                self.assertTrue(any(ev["type"] == "low_fuel" for ev in end_summary["events"]))
                self.assertEqual(len(end_summary["sessions"]), 1)
            finally:
                buf.close()
                conn.close()

    def test_clock_regression_fallback_and_cancelled_rewind_ignored(self) -> None:
        decoder = F1_26_SPEC.build_decoder()

        def _make_slots(st: float, frm: int, ovr: int, lap: int, fuel_kg: float, seq_base: int) -> dict[str, RawSlot]:
            lap_pkt = F1_26_PACKETS.pack_lap_data_packet(session_uid=7070, cars={0: {"position": 1, "current_lap": lap}})
            stat_pkt = F1_26_PACKETS.pack_car_status_packet(
                session_uid=7070,
                cars={0: {"fuel_in_tank_kg": fuel_kg, "fuel_capacity_kg": 110.0, "fuel_remaining_laps": 4.0}},
            )
            sess_pkt = F1_26_PACKETS.pack_session_packet(session_uid=7070, track_id=21, session_type=15)
            out: dict[str, RawSlot] = {}
            for offset, (ch, p) in enumerate([("f1.session", sess_pkt), ("f1.lap_data", lap_pkt), ("f1.car_status", stat_pkt)]):
                hdr = parse_f1_header(p)
                patched = (
                    F1_HEADER_STRUCT.pack(
                        hdr.packet_format,
                        hdr.game_year,
                        hdr.game_major,
                        hdr.game_minor,
                        hdr.packet_version,
                        hdr.packet_id,
                        hdr.session_uid,
                        float(st),
                        int(frm),
                        int(ovr),
                        hdr.player_car_index,
                        hdr.secondary_player_car_index,
                    )
                    + p[F1_HEADER_STRUCT.size :]
                )
                out[ch] = RawSlot(ch, patched, st, seq_base + offset)
            return out

        f1 = decoder.decode(RawSnapshot(1.0, _make_slots(183.161, 10546, 13964, lap=3, fuel_kg=9.8, seq_base=1)))
        self.assertIsNone(f1.rewind)

        # Cancelled rewind jitter (-0.017s) with identical frame_identifier must NOT trigger rewind
        f2 = decoder.decode(RawSnapshot(2.0, _make_slots(183.144, 10546, 13964, lap=3, fuel_kg=9.8, seq_base=10)))
        self.assertIsNone(f2.rewind)

        # Dropped FLBK packet: fallback detects large clock regression + frame drop and bypasses sanity clamps
        f3 = decoder.decode(RawSnapshot(3.0, _make_slots(175.0, 10000, 14000, lap=2, fuel_kg=10.5, seq_base=20)))
        self.assertIsNotNone(f3.rewind)
        assert f3.rewind is not None
        self.assertEqual(f3.rewind.source, "clock_regression")
        self.assertAlmostEqual(f3.rewind.to_game_time_s, 175.0, places=3)
        assert f3.own_car is not None
        assert f3.fuel is not None
        self.assertEqual(f3.own_car.current_lap, 2)
        self.assertAlmostEqual(f3.fuel.fuel_in_tank_kg, 10.5, places=3)

    def test_send_event_sets_ended_at_without_false_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "quit_send.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000700.0
                sampler = Sampler(buffer=buf, decoder=F1_26_SPEC.build_decoder(), conn=conn, clock=lambda: now)
                for ch, payload in sample_f1_packets(session_uid=6060, lap=2).items():
                    if ch in ("f1.session", "f1.lap_data"):
                        hdr = parse_f1_header(payload)
                        payload = (
                            F1_HEADER_STRUCT.pack(
                                2026,
                                26,
                                hdr.game_major,
                                hdr.game_minor,
                                hdr.packet_version,
                                hdr.packet_id,
                                hdr.session_uid,
                                183.144,
                                10547,
                                13965,
                                hdr.player_car_index,
                                hdr.secondary_player_car_index,
                            )
                            + payload[F1_HEADER_STRUCT.size :]
                        )
                        buf.ingest_datagram(payload, timestamp_s=now)
                sampler.tick()
                self.assertIsNone(inspect_database(db_path)["sessions"][0]["ended_at"])

                now = 1700000705.0
                send_raw = F1_26_PACKETS.pack_event_packet("SEND", session_uid=6060)
                send_hdr = parse_f1_header(send_raw)
                send_patched = (
                    F1_HEADER_STRUCT.pack(
                        send_hdr.packet_format,
                        send_hdr.game_year,
                        send_hdr.game_major,
                        send_hdr.game_minor,
                        send_hdr.packet_version,
                        send_hdr.packet_id,
                        send_hdr.session_uid,
                        183.144,
                        0,
                        0,
                        send_hdr.player_car_index,
                        send_hdr.secondary_player_car_index,
                    )
                    + send_raw[F1_HEADER_STRUCT.size :]
                )
                buf.ingest_datagram(send_patched, timestamp_s=now)
                frame = sampler.tick()
                self.assertIsNone(frame.rewind)

                summary = inspect_database(db_path)
                self.assertEqual(summary["sessions"][0]["ended_at"], now)
            finally:
                buf.close()
                conn.close()

    def test_step_burst_split_tick_guards_and_replay_clock_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "burst_and_clock.rec"
            db_path = Path(tmp) / "burst_and_clock.db"

            # Recording with simultaneous slot bursts + duplicate-channel boundary + SEND
            pkts1 = sample_f1_packets(session_uid=9191, lap=1, speed_kph=280)
            pkts2 = sample_f1_packets(session_uid=9191, lap=2, last_lap_ms=82100, speed_kph=300)
            send_pkt = F1_25_PACKETS.pack_event_packet("SEND", session_uid=9191)
            with RecordingWriter(rec_path, game_id="f1", transport="udp", created_at=1700000000.0) as w:
                seq = 0
                for ch, payload in pkts1.items():
                    seq += 1
                    w.write_slot(ch, payload, 10.000, seq)
                # Second frame only 2ms later -> duplicate channel must split into a new burst
                for ch, payload in pkts2.items():
                    seq += 1
                    w.write_slot(ch, payload, 10.002, seq)
                seq += 1
                w.write_event("f1.event", send_pkt, 12.500, seq)

            with ReplayBuffer(rec_path, speed=0.0) as buf:
                self.assertEqual(buf.step_burst(), len(pkts1))
                self.assertAlmostEqual(buf.last_timestamp_s, 10.000, places=3)
                self.assertEqual(buf.step_burst(), len(pkts2))
                self.assertAlmostEqual(buf.last_timestamp_s, 10.002, places=3)
                self.assertEqual(buf.step_burst(), 1)
                self.assertAlmostEqual(buf.last_timestamp_s, 12.500, places=3)
                self.assertTrue(buf.finished)

            # CLI --replay uses consistent recording timestamps for started_at, ended_at, heartbeat
            cfg_path = Path(tmp) / "replay_cfg.yaml"
            cfg_path.write_text(
                f'db:\n  path: "{db_path.as_posix()}"\nsampler:\n  game_id: f1\n',
                encoding="utf-8",
            )
            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                rc = sampler_cli(["--replay", str(rec_path), "--speed", "0"])
            self.assertEqual(rc, 0)
            summary = inspect_database(db_path)
            sess = summary["sessions"][0]
            self.assertAlmostEqual(sess["started_at"], 10.000, places=3)
            self.assertAlmostEqual(sess["ended_at"], 12.500, places=3)
            self.assertAlmostEqual(summary["heartbeat"]["updated_at"], 12.500, places=3)

            # Live split-burst guard: SampleSink skips own_car=None, EventSink backfills flashback.lap
            split_db = Path(tmp) / "split.db"
            conn = connect_db(split_db)
            apply_migrations(conn)
            buf2 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf2.open()
            try:
                now = 1700000900.0
                sampler = Sampler(buffer=buf2, decoder=F1_26_SPEC.build_decoder(), conn=conn, clock=lambda: now)

                def _hdr(p: bytes, st: float, frm: int, ovr: int) -> bytes:
                    h = parse_f1_header(p)
                    return (
                        F1_HEADER_STRUCT.pack(
                            h.packet_format, h.game_year, h.game_major, h.game_minor,
                            h.packet_version, h.packet_id, h.session_uid,
                            float(st), int(frm), int(ovr),
                            h.player_car_index, h.secondary_player_car_index,
                        )
                        + p[F1_HEADER_STRUCT.size :]
                    )

                # Initial full frame on Lap 2 at st=100.0
                for p in (
                    F1_26_PACKETS.pack_session_packet(session_uid=9292, track_id=21, session_type=15),
                    F1_26_PACKETS.pack_lap_data_packet(session_uid=9292, cars={0: {"position": 1, "current_lap": 2}}),
                ):
                    buf2.ingest_datagram(_hdr(p, 100.0, 5000, 5000), timestamp_s=now)
                sampler.tick()

                # Rewind tick receives ONLY f1.session first (own_car is None)
                now = 1700000901.0
                buf2.ingest_datagram(
                    _hdr(F1_26_PACKETS.pack_session_packet(session_uid=9292, track_id=21, session_type=15), 90.0, 4500, 5001),
                    timestamp_s=now,
                )
                sampler.tick()
                null_samples = conn.execute("SELECT COUNT(*) FROM samples WHERE lap_number IS NULL").fetchone()[0]
                self.assertEqual(null_samples, 0)

                # Next tick (1ms later) delivers f1.lap_data -> full sample written + flashback.lap backfilled
                now = 1700000901.001
                buf2.ingest_datagram(
                    _hdr(F1_26_PACKETS.pack_lap_data_packet(session_uid=9292, cars={0: {"position": 1, "current_lap": 2}}), 90.0, 4500, 5001),
                    timestamp_s=now,
                )
                sampler.tick()
                split_summary = inspect_database(split_db)
                self.assertEqual(split_summary["sample_count"], 1)
                fb_events = [ev for ev in split_summary["events"] if ev["type"] == "flashback"]
                self.assertEqual(len(fb_events), 1)
                self.assertEqual(fb_events[0]["lap"], 2)
            finally:
                buf2.close()
                conn.close()
