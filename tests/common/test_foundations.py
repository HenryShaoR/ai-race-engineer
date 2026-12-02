"""Phase 0 unit tests: config, logging, canonical model, event catalog, SQLite, record/replay."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from racing.app.harness.records import EventRecord, ToolResult
from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    FlagsState,
    FlagType,
    FuelState,
    NativeCode,
    NativeEvent,
    OwnCarState,
    Provenance,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
    TyreCorner,
    TyresState,
    WeatherState,
)
from racing.common.config import CONFIG_PATH, load_app_config, load_config
from racing.common.db import apply_migrations, connect_db
from racing.common.events.catalog import (
    EVENT_CATALOG,
    MANDATORY_EVENT_TYPES,
    EventType,
    filter_supported_events,
    get_preset_for_session,
    is_mandatory,
    spec_for,
)
from racing.common.logging import configure_logging
from racing.devtools.record import record_shm, record_udp
from racing.devtools.replay import inspect_recording, replay_recording
from racing.devtools.replay import main as replay_cli_main
from racing.sampler.buffers.replay import (
    RecordingReader,
    RecordingWriter,
    RecordType,
    ReplayBuffer,
)
from racing.sampler.buffers.shm import ShmBlockSpec
from tests.support.fakes import FakeClock
from tests.support.paths import REPO_ROOT


class ConfigAndLoggingTests(unittest.TestCase):
    def test_load_default_and_yaml_config(self) -> None:
        default_cfg = load_config()
        self.assertEqual(default_cfg.sampler.game_id, "auto")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "racing.yaml"
            cfg_path.write_text(
                "db:\n"
                "  path: custom/sim.db\n"
                "  busy_timeout_ms: 2500\n"
                "sampler:\n"
                "  game_id: f1\n"
                "  tick_hz: 15.0\n"
                "  games:\n"
                "    f1:\n"
                "      udp:\n"
                "        port: 20778\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.db.path, Path("custom/sim.db"))
            self.assertEqual(cfg.db.busy_timeout_ms, 2500)
            self.assertEqual(cfg.sampler.game_id, "f1")
            self.assertEqual(cfg.sampler.tick_hz, 15.0)
            self.assertEqual(cfg.sampler.games.f1.udp.port, 20778)
            self.assertEqual(cfg.sampler.games.f1.udp.host, "127.0.0.1")

    def test_moved_udp_keys_name_their_new_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "racing.yaml"
            cfg_path.write_text("sampler:\n  udp_host: 0.0.0.0\n  udp_port: 20778\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_config(cfg_path)
            message = str(ctx.exception)
            self.assertIn("config.sampler.udp_port moved to sampler.games.f1.udp.port", message)
            self.assertIn("config.sampler.udp_host moved to sampler.games.f1.udp.host", message)

    def test_gui_listens_on_the_network_only_when_allowed(self) -> None:
        self.assertEqual(load_config().gui.host, "127.0.0.1")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "racing.yaml"
            cfg_path.write_text("gui:\n  host: 0.0.0.0\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "set gui.allow_remote: true"):
                load_config(cfg_path)
            cfg_path.write_text("gui:\n  host: 0.0.0.0\n  allow_remote: true\n", encoding="utf-8")
            self.assertTrue(load_config(cfg_path).gui.allow_remote)

    def test_f1_udp_port_must_be_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "racing.yaml"
            for port in (0, 70000):
                cfg_path.write_text(f"sampler:\n  games:\n    f1:\n      udp:\n        port: {port}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "sampler.games.f1.udp.port must be 1-65535"):
                    load_config(cfg_path)

    def test_load_yaml_config_and_reject_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "racing.yaml"
            cfg_path.write_text(
                "log_level: debug\nsampler:\n  game_id: lmu\n  tick_hz: 10\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.log_level, "DEBUG")
            self.assertEqual(cfg.sampler.game_id, "lmu")
            self.assertEqual(cfg.sampler.tick_hz, 10.0)

            toml_path = Path(tmp) / "racing.toml"
            toml_path.write_text('[sampler]\ngame_id = "f1"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(toml_path)

    def test_example_config_matches_defaults_and_load_app_config(self) -> None:
        example_path = REPO_ROOT / "config.example.yaml"
        self.assertTrue(example_path.exists())
        self.assertEqual(load_config(example_path), load_config())
        self.assertEqual(CONFIG_PATH, Path("config.yaml"))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            missing = tmp_path / "missing.yaml"
            existing = tmp_path / "config.yaml"
            existing.write_text("log_level: debug\nsampler:\n  game_id: f1_26\n", encoding="utf-8")

            with mock.patch("racing.common.config.CONFIG_PATH", missing):
                self.assertEqual(load_app_config(), load_config())

            with mock.patch("racing.common.config.CONFIG_PATH", existing):
                loaded = load_app_config()
                self.assertEqual(loaded.log_level, "DEBUG")
                self.assertEqual(loaded.sampler.game_id, "f1_26")

    def test_configure_logging_idempotent_handlers(self) -> None:
        logger1 = configure_logging("INFO", "sampler")
        logger2 = configure_logging("DEBUG", "sampler")
        self.assertEqual(logger1.name, "racing.sampler")
        self.assertEqual(logger2.name, "racing.sampler")
        self.assertEqual(len(logger1.parent.handlers), 1)


class CanonicalModelTests(unittest.TestCase):
    def test_canonical_frame_round_trip_and_provenance(self) -> None:
        frame = CanonicalFrame(
            timestamp_s=123.45,
            session=SessionState(
                game_id="f1",
                session_uid="uid-1",
                session_type=SessionType.RACE,
                track_name="Monza",
                total_laps=53,
                session_time_left_s=1800.0,
                track_length_m=5793.0,
            ),
            standings=StandingsState(
                player_car_index=4,
                entries=[
                    DriverStanding(
                        car_index=4,
                        driver_name="Driver",
                        position=3,
                        current_lap=12,
                        lap_distance_m=2400.0,
                        last_lap_ms=82150,
                        best_lap_ms=81900,
                        gap_to_leader_s=4.2,
                        gap_to_car_ahead_s=1.1,
                        in_pits=False,
                        tyre_compound="medium",
                        pit_stops=1,
                    )
                ],
            ),
            own_car=OwnCarState(position=3, current_lap=12, speed_kph=298.5, gear=7),
            fuel=FuelState(fuel_in_tank_kg=38.4, fuel_capacity_kg=110.0, fuel_remaining_laps=24.0),
            tyres=TyresState(
                compound="medium",
                visual_compound="medium",
                age_laps=8,
                fl=TyreCorner(wear_pct=21.0, surface_temp_c=95.0),
            ),
            weather=WeatherState(air_temp_c=24.0, track_temp_c=35.0, weather_condition="clear"),
            flags=FlagsState(
                flag=FlagType.YELLOW,
                safety_car=SafetyCarStatus.VIRTUAL,
                sector_flags=(FlagType.NONE, FlagType.YELLOW, FlagType.NONE),
            ),
            native_events=[NativeEvent(code=NativeCode.RED_FLAG, timestamp_s=123.45, payload={"sector": 2})],
            freshness={"own_car": 123.45, "weather": 120.0},
            provenance={
                "fuel.fuel_in_tank_kg": Provenance.NATIVE,
                "fuel.fuel_remaining_laps": Provenance.DERIVED,
            },
        )

        encoded = json.dumps(frame.to_dict())
        decoded = CanonicalFrame.from_dict(json.loads(encoded))

        self.assertEqual(decoded, frame)
        self.assertEqual(decoded.field_provenance("fuel.fuel_in_tank_kg"), Provenance.NATIVE)
        self.assertEqual(decoded.field_provenance("fuel.fuel_remaining_laps"), Provenance.DERIVED)
        self.assertEqual(decoded.field_provenance("missing.field"), Provenance.UNAVAILABLE)

    def test_tool_result_and_event_expiry(self) -> None:
        ok_res = ToolResult.ok({"laps": 12.5}, data_age=0.2)
        self.assertTrue(ok_res.available)
        self.assertEqual(ToolResult.from_dict(ok_res.to_dict()), ok_res)

        missing = ToolResult.unavailable("Game does not expose brake temps", data_age=1.5)
        self.assertFalse(missing.available)
        self.assertIsNone(missing.data)

        ev = EventRecord(
            id=1,
            session_id=10,
            type="yellow_flag",
            priority=2,
            lap=5,
            created_at=100.0,
            valid_until=115.0,
            critical=True,
        )
        self.assertFalse(ev.is_expired(115.0))
        self.assertTrue(ev.is_expired(115.1))


class EventCatalogTests(unittest.TestCase):
    def test_spec_for_looks_up_a_stored_type_name(self) -> None:
        self.assertIs(spec_for("orange_flag"), EVENT_CATALOG[EventType.ORANGE_FLAG])
        self.assertIsNone(spec_for("no_such_event"))

    def test_mandatory_events_and_presets(self) -> None:
        for mandatory in MANDATORY_EVENT_TYPES:
            self.assertIn(mandatory, EVENT_CATALOG)
            self.assertFalse(EVENT_CATALOG[mandatory].mutable)
            self.assertTrue(is_mandatory(mandatory))

        self.assertFalse(is_mandatory("yellow_flag"))
        race_preset = get_preset_for_session(SessionType.RACE)
        quali_preset = get_preset_for_session(SessionType.QUALIFYING)
        practice_preset = get_preset_for_session(SessionType.PRACTICE)

        self.assertTrue(race_preset["safety_car"])
        self.assertFalse(quali_preset["safety_car"])
        self.assertTrue(practice_preset["red_flag"])
        self.assertFalse(practice_preset["yellow_flag"])

    def test_filter_supported_events_by_capabilities(self) -> None:
        partial_caps = {
            "flags.flag": Provenance.NATIVE,
            "fuel.fuel_in_tank_kg": Provenance.UNAVAILABLE,
        }
        supported_types = {spec.event_type for spec in filter_supported_events(partial_caps)}
        self.assertIn("red_flag", supported_types)
        self.assertIn("telemetry_lost", supported_types)
        self.assertNotIn("low_fuel", supported_types)


class DatabaseTests(unittest.TestCase):
    def test_wal_migrations_and_event_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "telemetry.db"
            conn = connect_db(db_path, busy_timeout_ms=3000)
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")

                first_run = apply_migrations(conn)
                self.assertEqual(first_run, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
                second_run = apply_migrations(conn)
                self.assertEqual(second_run, [])

                lap_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(laps)").fetchall()
                }
                self.assertTrue({"position_start", "position_end"}.issubset(lap_cols))

                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                expected_tables = {
                    "schema_migrations",
                    "sessions",
                    "current_state",
                    "laps",
                    "samples",
                    "events",
                    "heartbeat",
                    "subscriptions",
                    "settings",
                    "conversation_turns",
                }
                self.assertTrue(expected_tables.issubset(tables))

                with conn:
                    cur = conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        ("s1", "f1", "Spa", "race", 1000.0, "{}"),
                    )
                    session_id = cur.lastrowid
                    conn.execute(
                        "INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (session_id, "yellow_flag", 2, 4, 1010.0, 1025.0, "yflg-s2", '{"sector": 2}'),
                    )

                ro_conn = connect_db(db_path, read_only=True)
                try:
                    row = ro_conn.execute("SELECT type, valid_until FROM events").fetchone()
                    self.assertEqual(row["type"], "yellow_flag")
                    self.assertEqual(row["valid_until"], 1025.0)
                finally:
                    ro_conn.close()
            finally:
                conn.close()


class RecordReplayTests(unittest.TestCase):
    def _write_sample_recording(self, path: Path) -> None:
        with RecordingWriter(path, game_id="f1", transport="udp", created_at=1700000000.0) as w:
            w.write_slot("telemetry", b"slot-1", timestamp_s=10.0, seq=1)
            w.write_event("event", b"evt-yellow", timestamp_s=10.2, seq=2)
            w.write_event("event", b"evt-green", timestamp_s=10.4, seq=3)
            w.write_slot("telemetry", b"slot-2", timestamp_s=11.0, seq=4)

    def test_recording_round_trip_and_inspect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "session.rec"
            self._write_sample_recording(rec_path)

            header, records = RecordingReader(rec_path).read_all()
            self.assertEqual(header.game_id, "f1")
            self.assertEqual(header.transport, "udp")
            self.assertEqual(len(records), 4)
            self.assertEqual(records[0].record_type, RecordType.SLOT)
            self.assertEqual(records[1].record_type, RecordType.EVENT)
            self.assertEqual(records[3].data, b"slot-2")

            summary = inspect_recording(rec_path)
            self.assertEqual(summary.record_count, 4)
            self.assertEqual(summary.slot_count, 2)
            self.assertEqual(summary.event_count, 2)
            self.assertAlmostEqual(summary.duration_s, 1.0)
            self.assertEqual(summary.channels, {"telemetry": 2, "event": 2})

            self.assertEqual(replay_cli_main(["inspect", str(rec_path)]), 0)

    def test_replay_buffer_slots_and_event_queue_stepped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "stepped.rec"
            self._write_sample_recording(rec_path)

            with ReplayBuffer(rec_path, speed=0.0) as buf:
                self.assertEqual(buf.step(3), 3)
                snap1 = buf.snapshot()
                self.assertEqual(snap1.slots["telemetry"].data, b"slot-1")
                self.assertEqual([e.data for e in snap1.events], [b"evt-yellow", b"evt-green"])
                self.assertEqual(buf.drain_events(), [])
                self.assertFalse(buf.finished)

                self.assertEqual(buf.step(5), 1)
                snap2 = buf.snapshot()
                self.assertEqual(snap2.slots["telemetry"].data, b"slot-2")
                self.assertEqual(snap2.events, ())
                self.assertTrue(buf.finished)

    def test_replay_buffer_paced_with_fake_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "paced.rec"
            self._write_sample_recording(rec_path)
            clock = FakeClock(initial=50.0)

            with ReplayBuffer(rec_path, speed=2.0, clock=clock) as buf:
                snap0 = buf.snapshot()
                self.assertEqual(snap0.slots["telemetry"].data, b"slot-1")
                self.assertEqual(snap0.events, ())

                clock.advance(0.25)  # 0.25 * 2.0 = +0.5s virtual -> ts 10.5
                snap1 = buf.snapshot()
                self.assertEqual([e.data for e in snap1.events], [b"evt-yellow", b"evt-green"])
                self.assertEqual(snap1.slots["telemetry"].data, b"slot-1")

                clock.advance(0.30)  # total +0.55 * 2.0 = +1.1s virtual -> ts 11.1
                snap2 = buf.snapshot()
                self.assertEqual(snap2.slots["telemetry"].data, b"slot-2")
                self.assertTrue(buf.finished)

            snapshots = []
            ticks = replay_recording(
                rec_path,
                speed=0.0,
                on_snapshot=snapshots.append,
            )
            self.assertEqual(ticks, 4)
            self.assertEqual(snapshots[-1].slots["telemetry"].data, b"slot-2")

    def test_record_shm_with_mock_reader_and_record_udp_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = Path(tmp) / "shm.rec"
            seq_values = iter([b"AAA", b"AAA", b"BBB", None])

            def fake_reader(_name: str) -> bytes | None:
                return next(seq_values, None)

            recorded = record_shm(
                blocks={"physics": ShmBlockSpec("Local\\acpmf_physics", 0)},
                output_path=shm_path,
                game_id="acc",
                hz=1000.0,
                duration_s=0.1,
                reader=fake_reader,
                sleep_fn=lambda _dt: None,
            )
            self.assertEqual(recorded, 2)
            summary = inspect_recording(shm_path)
            self.assertEqual(summary.slot_count, 2)

            # Test UDP recording via loopback socket
            udp_path = Path(tmp) / "udp.rec"
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe_sock.bind(("127.0.0.1", 0))
            port = probe_sock.getsockname()[1]
            probe_sock.close()

            def send_packets() -> None:
                time.sleep(0.05)
                sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sender.sendto(b"pkt-slot", ("127.0.0.1", port))
                    sender.sendto(b"pkt-evt", ("127.0.0.1", port))
                finally:
                    sender.close()

            thread = threading.Thread(target=send_packets, daemon=True)
            thread.start()
            udp_count = record_udp(
                port=port,
                output_path=udp_path,
                game_id="f1",
                host="127.0.0.1",
                duration_s=1.0,
                max_packets=2,
                classifier=lambda p: ("evt", True) if b"evt" in p else ("car", False),
            )
            thread.join(timeout=1.0)
            self.assertEqual(udp_count, 2)
            udp_summary = inspect_recording(udp_path)
            self.assertEqual(udp_summary.slot_count, 1)
            self.assertEqual(udp_summary.event_count, 1)


if __name__ == "__main__":
    unittest.main()


def test_unknown_config_keys_are_rejected(tmp_path) -> None:
    import pytest

    path = tmp_path / "config.yaml"
    path.write_text("sampler:\n  acc_broadcast:\n    enabled: false\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown config key.*config.sampler: acc_broadcast"):
        load_config(path)
    path.write_text("voice:\n  realtime:\n    provider: gemini\n", encoding="utf-8")
    with pytest.raises(ValueError, match="config.voice.realtime: provider"):
        load_config(path)


def test_config_values_are_typed_and_validated(tmp_path) -> None:
    import pytest

    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  push_to_talk:\n    min_clip_ms: lots\n", encoding="utf-8")
    with pytest.raises(ValueError, match="config.voice.push_to_talk.min_clip_ms must be a number"):
        load_config(path)
    path.write_text("voice:\n  push_to_talk:\n    max_clip_ms: 10\n", encoding="utf-8")
    with pytest.raises(ValueError, match="max_clip_ms must be >= min_clip_ms"):
        load_config(path)
