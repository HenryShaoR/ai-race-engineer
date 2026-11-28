"""Phase 2 unit and integration tests: repositories, services, tools, registry, EventFeed, subscriptions, and CLI harness."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from racing.app.harness import Harness, LocalHarness
from racing.app.harness.repositories.sqlite import (
    SqliteRaceRepository,
    SqliteSubscriptionRepository,
)
from racing.app.harness.services import (
    CapabilityService,
    EventQueryService,
    FuelService,
    GapService,
    RaceSummaryService,
    TyreService,
)
from racing.app.harness.subscriptions import SubscriptionService
from racing.app.main import main as harness_cli
from racing.common.canonical import (
    DomainName,
    DriverStanding,
    FlagType,
    FlagsState,
    FuelState,
    MarshalZone,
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
from racing.common.db import apply_migrations, connect_db
from racing.common.event_types import MANDATORY_EVENT_TYPES
from racing.devtools.simulate_db import IncrementalDbSimulator, main as simulate_db_cli
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.decoders.maps.f1 import F1_25_SPEC, F1_26_SPEC, F1AutoDecoder
from racing.sampler.sampler import Sampler


class FakeClock:
    """Deterministic controllable clock for testing data age, expiry, and heartbeat staleness."""

    def __init__(self, initial: float = 0.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        self.now += delta_s


def _build_f1_replay_fixture(rec_path: Path) -> float:
    """Write a multi-lap F1 25 .rec fixture with fuel burn, pit refuel, tyre wear, flags, and CHQF."""
    seq = 0

    def emit_tick(
        writer: RecordingWriter,
        ts: float,
        *,
        lap: int,
        last_lap_ms: int,
        fuel_kg: float,
        fuel_rem_laps: float,
        in_pits: bool,
        fl_wear: float,
        tyre_age: int,
        marshal_flag: int = 0,
        events: tuple[str, ...] = (),
        p1_gap_s: float = 0.0,
        p2_gap_s: float = 1.6,
        p3_gap_s: float = 3.1,
    ) -> None:
        nonlocal seq
        pit_status = 2 if in_pits else 0
        packets = {
            "f1.session": F1_25_SPEC.pack_session_packet(
                session_uid=4242,
                track_id=11,
                session_type=15,
                total_laps=10,
                track_length_m=5793,
                marshal_zones=[(0.2, marshal_flag)],
                weather=1,
                air_temp_c=24,
                track_temp_c=36,
                rain_pct=5,
            ),
            "f1.participants": F1_25_SPEC.pack_participants_packet(
                session_uid=4242,
                names={0: "Leclerc", 1: "Norris", 2: "Verstappen"},
                player_car_index=1,
            ),
            "f1.lap_data": F1_25_SPEC.pack_lap_data_packet(
                session_uid=4242,
                player_car_index=1,
                cars={
                    0: {
                        "position": 1,
                        "current_lap": lap,
                        "last_lap_ms": 82400,
                        "best_lap_ms": 82100,
                        "gap_ahead_s": 0.0,
                        "gap_leader_s": p1_gap_s,
                        "lap_distance_m": 2200.0,
                    },
                    1: {
                        "position": 2,
                        "current_lap": lap,
                        "last_lap_ms": last_lap_ms,
                        "best_lap_ms": 82300,
                        "gap_ahead_s": p2_gap_s,
                        "gap_leader_s": p2_gap_s,
                        "sector": 1,
                        "sector1_ms": 27500,
                        "sector2_ms": 30100,
                        "pit_status": pit_status,
                        "lap_distance_m": 2050.0,
                    },
                    2: {
                        "position": 3,
                        "current_lap": lap,
                        "last_lap_ms": 83100,
                        "best_lap_ms": 82800,
                        "gap_ahead_s": round(p3_gap_s - p2_gap_s, 3),
                        "gap_leader_s": p3_gap_s,
                        "lap_distance_m": 1900.0,
                    },
                },
            ),
            "f1.car_telemetry": F1_25_SPEC.pack_car_telemetry_packet(
                session_uid=4242,
                player_car_index=1,
                cars={
                    1: {
                        "speed_kph": 288,
                        "gear": 7,
                        "rpm": 11400,
                        "surface_temps": (92, 93, 96, 97),
                        "inner_temps": (97, 98, 101, 102),
                        "pressures": (21.5, 21.5, 23.0, 23.0),
                    }
                },
            ),
            "f1.car_status": F1_25_SPEC.pack_car_status_packet(
                session_uid=4242,
                player_car_index=1,
                cars={
                    0: {"visual_compound": 16},
                    1: {
                        "fuel_in_tank_kg": fuel_kg,
                        "fuel_capacity_kg": 110.0,
                        "fuel_remaining_laps": fuel_rem_laps,
                        "actual_compound": 16,
                        "visual_compound": 16,
                        "tyres_age_laps": tyre_age,
                        "drs_allowed": True,
                    },
                    2: {"visual_compound": 17},
                },
            ),
            "f1.car_damage": F1_25_SPEC.pack_car_damage_packet(
                session_uid=4242,
                player_car_index=1,
                cars={
                    1: {
                        "tyres_wear": (round(fl_wear * 0.85, 2), round(fl_wear * 0.8, 2), fl_wear, round(fl_wear * 0.9, 2)),
                        "fl_wing_damage": 0,
                        "fr_wing_damage": 0,
                    }
                },
            ),
        }
        for ch, payload in packets.items():
            seq += 1
            writer.write_slot(ch, payload, timestamp_s=ts, seq=seq)
        for ev_code in events:
            seq += 1
            writer.write_event("f1.event", F1_25_SPEC.pack_event_packet(ev_code, session_uid=4242, player_car_index=1), timestamp_s=ts, seq=seq)

    with RecordingWriter(rec_path, game_id="f1", transport="udp") as writer:
        # Lap 1: clean burn 2.0 kg (positive fuel margin)
        emit_tick(writer, 1.0, lap=1, last_lap_ms=0, fuel_kg=20.0, fuel_rem_laps=0.5, in_pits=False, fl_wear=4.0, tyre_age=1)
        emit_tick(writer, 2.0, lap=1, last_lap_ms=0, fuel_kg=18.0, fuel_rem_laps=0.4, in_pits=False, fl_wear=7.0, tyre_age=1)
        # Lap 2: clean burn 2.0 kg + yellow flag debounced across 2 ticks
        emit_tick(writer, 3.0, lap=2, last_lap_ms=82500, fuel_kg=17.9, fuel_rem_laps=0.4, in_pits=False, fl_wear=8.0, tyre_age=2, marshal_flag=3)
        emit_tick(writer, 4.0, lap=2, last_lap_ms=82500, fuel_kg=15.9, fuel_rem_laps=0.3, in_pits=False, fl_wear=11.0, tyre_age=2, marshal_flag=3)
        # Lap 3: green flag (held >= 3 s, so green_flag fires on lap 4) + pit refuel anomaly (must be skipped from burn avg)
        emit_tick(writer, 5.0, lap=3, last_lap_ms=82200, fuel_kg=15.8, fuel_rem_laps=0.3, in_pits=False, fl_wear=12.0, tyre_age=3, marshal_flag=1)
        emit_tick(writer, 6.0, lap=3, last_lap_ms=82200, fuel_kg=26.0, fuel_rem_laps=4.35, in_pits=True, fl_wear=12.5, tyre_age=3, marshal_flag=1)
        # Lap 4 starts crossing the line with 25.9 kg (so lap 3 net delta is negative -> skipped)
        emit_tick(writer, 7.0, lap=4, last_lap_ms=89500, fuel_kg=25.9, fuel_rem_laps=5.25, in_pits=False, fl_wear=14.0, tyre_age=4, marshal_flag=1)
        # Low fuel threshold crossed (tank <= 5.0 laps, margin < 0) across 2 ticks + CHQF, then finish line on tick 10
        emit_tick(writer, 8.0, lap=4, last_lap_ms=89500, fuel_kg=10.0, fuel_rem_laps=-1.85, in_pits=False, fl_wear=16.0, tyre_age=4, marshal_flag=1)
        emit_tick(writer, 9.0, lap=4, last_lap_ms=89500, fuel_kg=8.0, fuel_rem_laps=-2.55, in_pits=False, fl_wear=19.0, tyre_age=4, events=("CHQF",), marshal_flag=1)
        emit_tick(writer, 10.0, lap=4, last_lap_ms=88000, fuel_kg=8.0, fuel_rem_laps=-2.55, in_pits=False, fl_wear=19.0, tyre_age=4)

    return 10.0


def _seed_synthetic_session(
    conn,
    *,
    session_uid: str = "syn-1",
    game_id: str = "acc",
    session_type: SessionType = SessionType.RACE,
    capabilities: dict[str, Provenance] | None = None,
    started_at: float = 100.0,
    updated_at: float = 120.0,
    heartbeat_status: str = "running",
    ended_at: float | None = None,
    standings: StandingsState | None = None,
    own_car: OwnCarState | None = None,
    fuel: FuelState | None = None,
    tyres: TyresState | None = None,
    flags: FlagsState | None = None,
    weather: WeatherState | None = None,
    session_state: SessionState | None = None,
) -> int:
    caps_json = json.dumps({k: v.value for k, v in (capabilities or {}).items()})
    with conn:
        cur = conn.execute(
            """
            INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, ended_at, capabilities)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_uid, game_id, "Spa", session_type.value, started_at, ended_at, caps_json),
        )
        session_id = int(cur.lastrowid)
        domain_map = {
            DomainName.SESSION: session_state or SessionState(
                game_id=game_id,
                session_uid=session_uid,
                session_type=session_type,
                track_name="Spa",
                total_laps=20,
                track_length_m=7004.0,
            ),
            DomainName.STANDINGS: standings,
            DomainName.OWN_CAR: own_car,
            DomainName.FUEL: fuel,
            DomainName.TYRES: tyres,
            DomainName.FLAGS: flags,
            DomainName.WEATHER: weather,
        }
        for domain, obj in domain_map.items():
            if obj is None:
                continue
            conn.execute(
                """
                INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, domain.value, json.dumps(obj.to_dict()), updated_at, 1),
            )
        conn.execute(
            """
            INSERT INTO heartbeat (id, updated_at, game_id, status)
            VALUES (1, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                updated_at = excluded.updated_at,
                game_id = excluded.game_id,
                status = excluded.status
            """,
            (updated_at, game_id, heartbeat_status),
        )
    return session_id


class ReplayBackedHarnessTests(unittest.TestCase):
    def test_repositories_services_and_tools_against_f1_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rec_path = tmp_path / "race.rec"
            db_path = tmp_path / "race.db"
            final_ts = _build_f1_replay_fixture(rec_path)

            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                buf = ReplayBuffer(rec_path, speed=0.0)
                sampler = Sampler(
                    buffer=buf,
                    decoder=F1AutoDecoder(),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                )
                ticks = sampler.run_replay()
                self.assertEqual(ticks, 10)

                repo = SqliteRaceRepository(conn)
                sess = repo.active_session()
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertEqual(sess.track, "Monza")
                self.assertEqual(sess.session_type, SessionType.RACE)

                laps = repo.laps(n=10, session_id=sess.id)
                self.assertEqual([l.lap_number for l in laps], [1, 2, 3, 4])
                self.assertGreaterEqual(len(repo.samples(limit=50, session_id=sess.id)), 4)

                clock = FakeClock(initial=final_ts + 0.5)
                with LocalHarness.from_db(conn, clock=clock, stale_threshold_s=5.0) as harness:
                    self.assertIsInstance(harness, Harness)
                    tools = harness.list_tools("canonical")
                    tool_names = {t["name"] for t in tools}
                    self.assertIn("get_race_summary", tool_names)
                    self.assertIn("get_tyre_status", tool_names)
                    self.assertIn("get_fuel_status", tool_names)
                    self.assertIn("get_leaderboard", tool_names)
                    self.assertIn("get_gap_to", tool_names)
                    self.assertIn("get_recent_events", tool_names)
                    self.assertIn("get_capabilities", tool_names)

                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    self.assertAlmostEqual(fuel_res.data_age, 0.5, places=3)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["fuel_in_tank_kg"], 8.0, places=2)
                    # Recent 3-lap window includes Lap 2 (2.1 kg), Lap 3 refuel (skipped), and Lap 4 (17.9 kg) -> avg 10.0 kg across 2 samples
                    self.assertAlmostEqual(fuel_res.data["burn_per_lap_kg"], 10.0, places=2)
                    self.assertEqual(fuel_res.data["burn_sample_laps"], 2)
                    self.assertEqual(fuel_res.data["remaining_laps_provenance"], "native")
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 4.1, places=2)
                    self.assertAlmostEqual(fuel_res.data["margin_laps"], -2.55, places=2)
                    self.assertEqual(fuel_res.data["margin_laps_provenance"], "native")
                    self.assertIs(fuel_res.data["refueling_allowed"], False)
                    self.assertIs(fuel_res.data["fuel_saving_needed"], True)
                    self.assertIs(fuel_res.data["pit_needed_for_fuel"], False)

                    tyre_res = harness.call("get_tyre_status")
                    self.assertTrue(tyre_res.available)
                    assert tyre_res.data is not None
                    self.assertEqual(tyre_res.data["compound"], "soft")
                    self.assertEqual(tyre_res.data["wear_summary"]["max_wear_corner"], "fl")
                    self.assertAlmostEqual(tyre_res.data["wear_summary"]["max_wear_pct"], 19.0, places=2)
                    self.assertGreater(tyre_res.data["wear_summary"]["wear_rate_pct_per_lap"], 3.0)
                    self.assertIsNotNone(tyre_res.data["wear_summary"]["estimated_laps_to_cliff"])

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertEqual(gap_ahead.data["target"]["driver_name"], "Leclerc")
                    self.assertAlmostEqual(gap_ahead.data["gap_s"], 1.6, places=2)
                    self.assertEqual(gap_ahead.data["gap_provenance"], "native")

                    gap_name = harness.call("get_gap_to", {"target": "verstappen"})
                    self.assertTrue(gap_name.available)
                    assert gap_name.data is not None
                    self.assertEqual(gap_name.data["direction"], "behind")
                    self.assertAlmostEqual(gap_name.data["gap_s"], 1.5, places=2)

                    lb = harness.call("get_leaderboard", {"top_n": 2, "around_player": 1})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(len(lb.data["entries"]), 3)
                    self.assertEqual(lb.data["player_position"], 2)

                    recent = harness.call("get_recent_events", {"n": 10})
                    self.assertTrue(recent.available)
                    assert recent.data is not None
                    ev_types = [e["type"] for e in recent.data["events"]]
                    self.assertIn("yellow_flag", ev_types)
                    self.assertIn("green_flag", ev_types)
                    self.assertIn("low_fuel", ev_types)
                    self.assertIn("pit_entry", ev_types)
                    self.assertIn("pit_exit", ev_types)
                    self.assertIn("race_finished", ev_types)

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["track"], "Monza")
                    self.assertTrue(summary.data["fuel"]["available"])
                    self.assertTrue(summary.data["tyres"]["available"])
                    self.assertTrue(summary.data["position_and_gaps"]["available"])
                    self.assertIn("yellow_flag", summary.data["subscriptions"]["subscribed"])
            finally:
                conn.close()


class DerivedMetricsAndDegradationTests(unittest.TestCase):
    def test_derived_fuel_and_derived_gaps_and_partial_tyre_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "partial.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "session.session_type": Provenance.NATIVE,
                    "session.track_length_m": Provenance.NATIVE,
                    "own_car.current_lap": Provenance.NATIVE,
                    "own_car.position": Provenance.NATIVE,
                    "own_car.speed_kph": Provenance.NATIVE,
                    "fuel.fuel_in_tank_kg": Provenance.NATIVE,
                    "fuel.fuel_remaining_laps": Provenance.UNAVAILABLE,
                    "tyres.compound": Provenance.NATIVE,
                    "tyres.fl.surface_temp_c": Provenance.NATIVE,
                    "tyres.fl.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.fr.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.rl.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.rr.wear_pct": Provenance.UNAVAILABLE,
                    "standings.entries": Provenance.NATIVE,
                }
                sid = _seed_synthetic_session(
                    conn,
                    session_uid="partial-1",
                    game_id="ac",
                    capabilities=caps,
                    updated_at=120.0,
                    own_car=OwnCarState(position=2, current_lap=4, speed_kph=216.0, lap_distance_m=3000.0),
                    fuel=FuelState(fuel_in_tank_kg=25.0, fuel_capacity_kg=80.0, fuel_remaining_laps=None),
                    tyres=TyresState(
                        compound="medium",
                        age_laps=3,
                        fl=TyreCorner(surface_temp_c=88.5),
                        fr=TyreCorner(surface_temp_c=90.0),
                        rl=TyreCorner(surface_temp_c=84.0),
                        rr=TyreCorner(surface_temp_c=85.0),
                    ),
                    standings=StandingsState(
                        player_car_index=1,
                        entries=[
                            DriverStanding(car_index=0, driver_name="Alice", position=1, current_lap=4, lap_distance_m=3350.0, last_lap_ms=140080),
                            DriverStanding(car_index=1, driver_name="Bob", position=2, current_lap=4, lap_distance_m=3000.0, last_lap_ms=139500),
                            DriverStanding(car_index=2, driver_name="Charlie", position=3, current_lap=4, lap_distance_m=2850.0, last_lap_ms=141000),
                        ],
                    ),
                )
                with conn:
                    conn.execute(
                        """
                        INSERT INTO laps (
                            session_id, lap_number, driver_car_index, lap_time_ms,
                            compound, fuel_start_kg, fuel_end_kg, is_valid, recorded_at
                        )
                        VALUES (?, 1, 1, 140000, 'medium', 30.0, 27.5, 1, 105.0),
                               (?, 2, 1, 139500, 'medium', 27.5, 25.0, 1, 115.0)
                        """,
                        (sid, sid),
                    )

                clock = FakeClock(initial=120.5)
                with LocalHarness.from_db(conn, clock=clock) as harness:
                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["burn_per_lap_kg"], 2.5, places=2)
                    self.assertEqual(fuel_res.data["remaining_laps_provenance"], "derived")
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 10.0, places=2)

                    cap_res = harness.call("get_capabilities")
                    self.assertTrue(cap_res.available)
                    assert cap_res.data is not None
                    self.assertIn(
                        "fuel.fuel_remaining_laps",
                        cap_res.data["fields"]["derived"]["fuel"],
                    )

                    tyre_res = harness.call("get_tyre_status")
                    self.assertTrue(tyre_res.available)
                    assert tyre_res.data is not None
                    self.assertEqual(tyre_res.data["corners"]["fl"]["surface_temp_c"], 88.5)
                    self.assertFalse(tyre_res.data["corners"]["fl"]["wear_pct"]["available"])
                    self.assertFalse(tyre_res.data["wear_summary"]["available"])
                    self.assertIn("wear", tyre_res.data["wear_summary"]["reason"].lower())

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertEqual(gap_ahead.data["gap_provenance"], "derived")
                    # 350m ahead at 50.0 m/s (7004 / 140.080) -> 7.0s
                    self.assertAlmostEqual(gap_ahead.data["gap_s"], 7.0, places=2)
                    self.assertEqual(gap_ahead.data["pace_trend"], "faster")

                    lb = harness.call("get_leaderboard")
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(lb.data["entries"][1]["gap_to_leader_provenance"], "derived")
            finally:
                conn.close()

    def test_unavailable_domain_excluded_from_registry_and_summary_degrades_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "minimal.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "session.session_type": Provenance.NATIVE,
                    "own_car.position": Provenance.NATIVE,
                    "own_car.current_lap": Provenance.NATIVE,
                    "fuel.fuel_in_tank_kg": Provenance.UNAVAILABLE,
                    "tyres.compound": Provenance.UNAVAILABLE,
                    "standings.entries": Provenance.UNAVAILABLE,
                }
                _seed_synthetic_session(
                    conn,
                    capabilities=caps,
                    own_car=OwnCarState(position=5, current_lap=2),
                )
                with LocalHarness.from_db(conn, clock=FakeClock(120.5)) as harness:
                    tool_names = {t["name"] for t in harness.list_tools()}
                    self.assertIn("get_race_summary", tool_names)
                    self.assertNotIn("get_fuel_status", tool_names)
                    self.assertNotIn("get_tyre_status", tool_names)
                    self.assertNotIn("get_leaderboard", tool_names)
                    self.assertNotIn("get_gap_to", tool_names)

                    fuel_call = harness.call("get_fuel_status")
                    self.assertFalse(fuel_call.available)
                    self.assertIn("missing fields", fuel_call.reason or "")

                    unknown_call = harness.call("nonexistent_tool")
                    self.assertFalse(unknown_call.available)

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertFalse(summary.data["fuel"]["available"])
                    self.assertFalse(summary.data["tyres"]["available"])
                    self.assertFalse(summary.data["position_and_gaps"]["available"])
            finally:
                conn.close()


class EventFeedAndSubscriptionTests(unittest.TestCase):
    def test_cursor_starts_at_latest_expiry_filtering_and_heartbeat_telemetry_lost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                sid = _seed_synthetic_session(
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

    def test_subscription_presets_mandatory_mute_expiry_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "subs.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "flags.flag": Provenance.NATIVE,
                    "flags.safety_car": Provenance.NATIVE,
                    "weather.weather_condition": Provenance.NATIVE,
                }
                sid = _seed_synthetic_session(
                    conn,
                    session_type=SessionType.UNKNOWN,
                    capabilities=caps,
                    started_at=100.0,
                    updated_at=100.0,
                    own_car=OwnCarState(current_lap=4),
                    flags=FlagsState(flag=FlagType.YELLOW),
                )
                clock = FakeClock(initial=100.5)
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as harness:
                    # Mandatory events cannot be unsubscribed or muted
                    for mandatory_type in sorted(MANDATORY_EVENT_TYPES):
                        unsub = harness.call("unsubscribe", {"event_type": mandatory_type})
                        self.assertFalse(unsub.available)
                        muted = harness.call("mute_for", {"event_type": mandatory_type, "laps": 2})
                        self.assertFalse(muted.available)

                    # Subscribe to yellow_flag while yellow flag is active reports active state
                    sub_res = harness.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_res.available)
                    assert sub_res.data is not None
                    self.assertEqual(sub_res.data["applies_to"], "future_events_only")
                    self.assertTrue(sub_res.data["currently_active"])

                    # Session type resolves from UNKNOWN -> PRACTICE without clobbering user's yellow_flag subscribe
                    with conn:
                        conn.execute(
                            "UPDATE sessions SET session_type = 'practice' WHERE id = ?",
                            (sid,),
                        )
                    catalog_res = harness.call("get_event_types")
                    self.assertTrue(catalog_res.available)
                    assert catalog_res.data is not None
                    by_type = {e["event_type"]: e for e in catalog_res.data["event_types"]}
                    self.assertTrue(by_type["yellow_flag"]["subscribed"])
                    self.assertFalse(by_type["safety_car"]["subscribed"])
                    self.assertFalse(by_type["weather_change"]["subscribed"])

                    # Mute yellow_flag for 3 laps (from lap 4 -> muted_until_lap 7)
                    mute_res = harness.call("mute_for", {"event_type": "yellow_flag", "laps": 3})
                    self.assertTrue(mute_res.available)
                    assert mute_res.data is not None
                    self.assertEqual(mute_res.data["muted_until_lap"], 7)

                # Simulate app restart with a fresh LocalHarness instance reading persisted subscriptions
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as restarted:
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, payload)
                            VALUES (?, 'yellow_flag', 2, 5, 100.5, 120.0, '{"lap":5}'),
                                   (?, 'yellow_flag', 2, 7, 100.5, 120.0, '{"lap":7}')
                            """,
                            (sid, sid),
                        )
                    polled = restarted.poll_events()
                    self.assertEqual(len(polled), 1)
                    self.assertEqual(polled[0].lap, 7)

                    # Mute should now be cleared in DB
                    cat_after = restarted.call("get_event_types")
                    by_type_after = {e["event_type"]: e for e in cat_after.data["event_types"]}
                    self.assertIsNone(by_type_after["yellow_flag"]["muted_until_lap"])
                    self.assertFalse(by_type_after["yellow_flag"]["currently_muted"])
            finally:
                conn.close()


class RegistryProvidersAndCliTests(unittest.TestCase):
    def test_provider_schema_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "schemas.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                _seed_synthetic_session(
                    conn,
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE,
                        "own_car.current_lap": Provenance.NATIVE,
                        "own_car.ers_store_energy_j": Provenance.NATIVE,
                        "standings.entries": Provenance.NATIVE,
                    },
                )
                with LocalHarness.from_db(conn) as harness:
                    openai_defs = harness.list_tools("openai")
                    self.assertTrue(all(d["type"] == "function" and "function" in d for d in openai_defs))
                    rt_defs = harness.list_tools("openai_realtime")
                    self.assertTrue(all(d["type"] == "function" and "name" in d for d in rt_defs))
                    gemini_defs = harness.list_tools("gemini")
                    self.assertTrue(all("name" in d and "description" in d for d in gemini_defs))
                    forbidden_gemini = {"additionalProperties", "default", "minimum", "maximum", "$schema"}

                    def _walk_schema(obj: object) -> list[str]:
                        found: list[str] = []
                        if isinstance(obj, dict):
                            for k, v in obj.items():
                                if k in forbidden_gemini:
                                    found.append(k)
                                found.extend(_walk_schema(v))
                        elif isinstance(obj, list):
                            for item in obj:
                                found.extend(_walk_schema(item))
                        return found

                    self.assertEqual(_walk_schema(gemini_defs), [])
                    for d in gemini_defs:
                        if "parameters" in d:
                            self.assertTrue(d["parameters"].get("properties"), msg=d)
                    no_arg_defs = {d["name"]: d for d in gemini_defs}
                    self.assertNotIn("parameters", no_arg_defs["get_race_summary"])
                    self.assertNotIn("parameters", no_arg_defs["get_ers_status"])
                    self.assertIn("parameters", no_arg_defs["get_recent_events"])
                    self.assertIn("parameters", no_arg_defs["get_lap_times"])
                    self.assertIn("last_n", no_arg_defs["get_lap_times"]["parameters"]["properties"])
                    self.assertIn("parameters", no_arg_defs["get_track_map"])
                    self.assertIn("nearby_only", no_arg_defs["get_track_map"]["parameters"]["properties"])
                    anthropic_defs = harness.list_tools("anthropic")
                    self.assertTrue(all("name" in d and "input_schema" in d for d in anthropic_defs))
                    with self.assertRaises(ValueError):
                        harness.list_tools("unknown_provider")
            finally:
                conn.close()

    def test_cli_tools_call_and_events_with_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "cli.rec"
            _build_f1_replay_fixture(rec_path)
            cfg_path = Path(tmp) / "replay.yaml"
            cfg_path.write_text("sampler:\n  game_id: f1\n", encoding="utf-8")

            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--replay", str(rec_path), "--json", "tools", "--provider", "openai"])
                self.assertEqual(rc, 0)
                tools_out = json.loads(stdout.getvalue())
                self.assertGreaterEqual(len(tools_out), 10)

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--replay", str(rec_path), "--json", "call", "get_gap_to", "--arg", "target=ahead"])
                self.assertEqual(rc, 0)
                gap_out = json.loads(stdout.getvalue())
                self.assertTrue(gap_out["available"])
                self.assertEqual(gap_out["data"]["target"]["driver_name"], "Leclerc")

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli([
                        "--replay",
                        str(rec_path),
                        "--json",
                        "events",
                        "--unsubscribe",
                        "yellow_flag",
                    ])
                self.assertEqual(rc, 0)
                events_out = json.loads(stdout.getvalue())
                ev_types = [e["type"] for e in events_out]
                self.assertNotIn("yellow_flag", ev_types)
                self.assertIn("low_fuel", ev_types)
                self.assertIn("race_finished", ev_types)

            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    harness_cli(["--config", str(cfg_path), "tools"])

    def test_cli_max_ticks_partial_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "partial_cli.rec"
            _build_f1_replay_fixture(rec_path)
            cfg_path = Path(tmp) / "partial_replay.yaml"
            cfg_path.write_text("sampler:\n  game_id: f1\n", encoding="utf-8")
            stdout = io.StringIO()
            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli([
                        "--replay",
                        str(rec_path),
                        "--max-ticks",
                        "4",
                        "--json",
                        "call",
                        "get_race_summary",
                    ])
            self.assertEqual(rc, 0)
            res = json.loads(stdout.getvalue())
            self.assertTrue(res["available"])
            self.assertEqual(res["data"]["session"]["current_lap"], 2)


def derive_midrace_db(
    source_db: Path,
    target_db: Path,
    *,
    target_sample_id: int,
) -> float:
    """Create a mid-race SQLite database snapshot from source_db at target_sample_id."""
    src = connect_db(source_db, read_only=True)
    dst = connect_db(target_db)
    try:
        src.backup(dst)
        sample_row = dst.execute(
            "SELECT id, session_id, lap_number, recorded_at, payload FROM samples WHERE id = ?",
            (int(target_sample_id),),
        ).fetchone()
        if sample_row is None:
            raise ValueError(f"Sample id {target_sample_id} not found in {source_db}")

        session_id = int(sample_row["session_id"])
        sample_ts = float(sample_row["recorded_at"])
        sample_lap = int(sample_row["lap_number"]) if sample_row["lap_number"] is not None else 1
        sample_payload = json.loads(sample_row["payload"])
        own_car = sample_payload["own_car"]

        with dst:
            dst.execute("UPDATE sessions SET ended_at = NULL WHERE id = ?", (session_id,))
            dst.execute("DELETE FROM samples WHERE session_id = ? AND id > ?", (session_id, int(target_sample_id)))
            dst.execute("DELETE FROM laps WHERE session_id = ? AND recorded_at > ?", (session_id, sample_ts))
            dst.execute("DELETE FROM events WHERE session_id = ? AND created_at > ?", (session_id, sample_ts))
            dst.execute(
                "UPDATE heartbeat SET updated_at = ?, status = 'running' WHERE id = 1",
                (sample_ts,),
            )

            for domain in ("own_car", "fuel", "tyres", "weather", "flags"):
                if domain in sample_payload:
                    dst.execute(
                        """
                        UPDATE current_state
                        SET payload = ?, updated_at = ?
                        WHERE session_id = ? AND domain = ?
                        """,
                        (json.dumps(sample_payload[domain]), sample_ts, session_id, domain),
                    )

            sess_row = dst.execute(
                "SELECT payload, updated_at FROM current_state WHERE session_id = ? AND domain = 'session'",
                (session_id,),
            ).fetchone()
            if sess_row is not None:
                sess_payload = json.loads(sess_row["payload"])
                orig_ts = float(sess_row["updated_at"])
                if sess_payload.get("session_time_left_s") is not None:
                    sess_payload["session_time_left_s"] = round(
                        float(sess_payload["session_time_left_s"]) + max(0.0, orig_ts - sample_ts),
                        1,
                    )
                dst.execute(
                    """
                    UPDATE current_state
                    SET payload = ?, updated_at = ?
                    WHERE session_id = ? AND domain = 'session'
                    """,
                    (json.dumps(sess_payload), sample_ts, session_id),
                )

            st_row = dst.execute(
                "SELECT payload FROM current_state WHERE session_id = ? AND domain = 'standings'",
                (session_id,),
            ).fetchone()
            if st_row is not None:
                st_payload = json.loads(st_row["payload"])
                player_idx = st_payload.get("player_car_index")
                entries = st_payload.get("entries", [])
                player_pos = own_car.get("position")
                for entry in entries:
                    entry["current_lap"] = sample_lap
                    if entry.get("car_index") == player_idx:
                        entry["position"] = player_pos
                        entry["lap_distance_m"] = own_car.get("lap_distance_m")
                        entry["last_lap_ms"] = own_car.get("last_lap_time_ms")
                if player_pos == 2:
                    for entry in entries:
                        if entry.get("car_index") == 0:
                            entry["position"] = 1
                            entry["gap_to_leader_s"] = 0.0
                            entry["gap_to_car_ahead_s"] = 0.0
                        elif entry.get("car_index") == player_idx:
                            entry["position"] = 2
                            entry["gap_to_leader_s"] = 1.85
                            entry["gap_to_car_ahead_s"] = 1.85
                        elif entry.get("position") == 3:
                            entry["gap_to_leader_s"] = 4.25
                            entry["gap_to_car_ahead_s"] = 2.40
                elif player_pos is not None and player_pos > 1:
                    others = [e for e in entries if e.get("car_index") != player_idx]
                    others.sort(key=lambda e: (e["position"], e["car_index"]))
                    next_pos = 1
                    for other in others:
                        if next_pos == player_pos:
                            next_pos += 1
                        other["position"] = next_pos
                        next_pos += 1
                    entries.sort(key=lambda e: (e["position"], e["car_index"]))
                    for idx, entry in enumerate(entries):
                        entry["gap_to_leader_s"] = round(idx * 0.8, 3)
                        entry["gap_to_car_ahead_s"] = 0.0 if idx == 0 else 0.8
                entries.sort(key=lambda e: (e["position"], e["car_index"]))
                dst.execute(
                    """
                    UPDATE current_state
                    SET payload = ?, updated_at = ?
                    WHERE session_id = ? AND domain = 'standings'
                    """,
                    (json.dumps(st_payload), sample_ts, session_id),
                )
        return sample_ts
    finally:
        dst.close()
        src.close()


def _build_five_lap_race_db(db_path: Path, *, wing_damage_fr_pct: float = 17.0) -> None:
    """Build a self-contained 5-lap f1_25 SQLite DB with 300 samples, flashbacks, and events."""
    caps = F1_25_SPEC.build_decoder().capabilities()
    caps_json = json.dumps({k: v.value for k, v in caps.items()})
    track_length_m = 5408.0

    named_cars = [
        (19, "HenryShao"),
        (0, "EJ Drifts"),
        (2, "Costadragon"),
        (1, "HUMAN"),
        (4, "TheBearMan"),
        (6, "Waffle"),
    ]
    used_indices = {idx for idx, _ in named_cars}
    extra_indices = [idx for idx in range(20) if idx not in used_indices]
    driver_names = named_cars + [
        (car_idx, f"Driver{pos}")
        for pos, car_idx in enumerate(extra_indices, start=len(named_cars) + 1)
    ]

    standings_entries = [
        DriverStanding(
            car_index=car_idx,
            driver_name=name,
            position=pos,
            current_lap=5,
            lap_distance_m=205.0 if pos == 1 else max(0.0, 4400.0 - pos * 150.0),
            last_lap_ms=89800 if pos == 1 else 95000 + pos * 200,
            best_lap_ms=None,
            gap_to_leader_s=0.0 if pos == 1 else round(16.0 + pos * 1.75, 3),
            gap_to_car_ahead_s=0.0 if pos == 1 else (19.5 if pos == 2 else 1.75),
            in_pits=False,
            tyre_compound="soft",
            pit_stops=0,
        )
        for pos, (car_idx, name) in enumerate(driver_names, start=1)
    ]

    conn = connect_db(db_path)
    try:
        apply_migrations(conn)
        with conn:
            cur = conn.execute(
                """
                INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, ended_at, capabilities)
                VALUES (?, 'f1_25', 'Sakhir', 'race', 20.0, 620.0, ?)
                """,
                ("5177226225608073412", caps_json),
            )
            sid = int(cur.lastrowid)

            last_sample_payload: dict[str, object] = {}
            for k in range(300):
                ts = 22.0 + k * 2.0
                lap = (k // 60) + 1
                in_lap_idx = k % 60
                is_final = k == 299
                age_laps = 5 if is_final else (lap - 1)
                lap_dist = 205.0 if is_final else round((in_lap_idx / 60.0) * track_length_m, 2)
                sector = 1 if is_final else (in_lap_idx // 20) + 1
                if lap == 1:
                    pos = 16
                elif lap == 2 and k < 75:
                    pos = 2
                else:
                    pos = 1

                rl_wear = round(k / 29.9, 2)
                fuel_kg = round(max(5.80, 14.0 - k * (8.2 / 299.0)), 3)
                flag_val = FlagType.YELLOW if k in (23, 24) else FlagType.NONE
                last_lap_ms = None if lap == 1 else 89800

                own_car = OwnCarState(
                    position=pos,
                    current_lap=lap,
                    current_lap_time_ms=16 if is_final else in_lap_idx * 1500,
                    last_lap_time_ms=last_lap_ms,
                    sector=sector,
                    sector1_time_ms=28800,
                    sector2_time_ms=38500,
                    current_lap_invalid=False,
                    lap_distance_m=lap_dist,
                    speed_kph=240.0,
                    gear=6,
                    rpm=10800,
                    drs_allowed=lap >= 2 and not is_final,
                    drs_active=False,
                    in_pits=False,
                    pit_limiter=False,
                    ers_deploy_mode="none",
                    wing_damage_fl_pct=0.0,
                    wing_damage_fr_pct=wing_damage_fr_pct,
                )
                fuel_state = FuelState(
                    fuel_in_tank_kg=fuel_kg,
                    fuel_capacity_kg=110.0,
                    fuel_remaining_laps=round(fuel_kg / 1.60, 2),
                )
                tyres_state = TyresState(
                    compound="C3",
                    visual_compound="soft",
                    age_laps=age_laps,
                    fl=TyreCorner(wear_pct=round(rl_wear * 0.85, 2), surface_temp_c=57.0, inner_temp_c=98.0, pressure_psi=24.2),
                    fr=TyreCorner(wear_pct=round(rl_wear * 0.65, 2), surface_temp_c=53.0, inner_temp_c=94.0, pressure_psi=24.2),
                    rl=TyreCorner(wear_pct=rl_wear, surface_temp_c=68.0, inner_temp_c=105.0, pressure_psi=21.3),
                    rr=TyreCorner(wear_pct=round(rl_wear * 0.8, 2), surface_temp_c=66.0, inner_temp_c=102.0, pressure_psi=21.3),
                )
                weather_state = WeatherState(
                    air_temp_c=24.0,
                    track_temp_c=31.0,
                    weather_condition="clear",
                    rain_pct=1.0,
                )
                flags_state = FlagsState(flag=flag_val, safety_car=SafetyCarStatus.NONE)
                sample_payload = {
                    "own_car": own_car.to_dict(),
                    "fuel": fuel_state.to_dict(),
                    "tyres": tyres_state.to_dict(),
                    "weather": weather_state.to_dict(),
                    "flags": flags_state.to_dict(),
                }
                last_sample_payload = sample_payload
                conn.execute(
                    """
                    INSERT INTO samples (session_id, lap_number, sector, recorded_at, game_time_s, payload)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (sid, lap, sector, ts, round(ts - 20.0, 3), json.dumps(sample_payload)),
                )

            laps_rows = [
                (1, 98700, 35900, 40500, 22300, 13.60, 12.00, 140.0),
                (2, 89500, 28750, 39000, 21750, 12.00, 10.40, 260.0),
                # Flashback gap between Lap 2 end (10.40) and Lap 3 start (9.05 -> 1.35 kg gap)
                (3, 89000, 28700, 38500, 21800, 9.05, 8.75, 380.0),
                # Flashback gap between Lap 3 end (8.75) and Lap 4 start (8.05 -> 0.70 kg gap)
                (4, 90400, 29100, 38800, 22500, 8.05, 7.40, 500.0),
                (5, 89800, 29050, 38750, 22000, 7.40, 5.80, 618.0),
            ]
            for lap_no, lt_ms, s1, s2, s3, f_start, f_end, rec_at in laps_rows:
                conn.execute(
                    """
                    INSERT INTO laps (
                        session_id, lap_number, driver_car_index, lap_time_ms,
                        sector1_ms, sector2_ms, sector3_ms, compound,
                        fuel_start_kg, fuel_end_kg, is_valid, recorded_at, completed_game_time_s
                    )
                    VALUES (?, ?, 19, ?, ?, ?, ?, 'soft', ?, ?, 1, ?, ?)
                    """,
                    (sid, lap_no, lt_ms, s1, s2, s3, f_start, f_end, rec_at, rec_at - 20.0),
                )

            events_rows = [
                ("low_fuel", 2, 1, 40.0, 85.0, "low_fuel:5.0", {"threshold_laps": 5.0, "fuel_remaining_laps": 3.5}),
                ("flashback", 3, 1, 68.0, 83.0, "flashback:40.000", {"from_game_time_s": 48.0, "to_game_time_s": 40.0}),
                ("yellow_flag", 2, 1, 69.0, 84.0, "flag:yellow:1", {"flag": "yellow"}),
                ("drs_state_changed", 3, 2, 155.0, 170.0, "native:DRSE:2", {"enabled": True, "native_code": "DRSE"}),
                ("flashback", 3, 3, 340.0, 355.0, "flashback:310.000", {"from_game_time_s": 320.0, "to_game_time_s": 310.0}),
                ("flashback", 3, 4, 460.0, 475.0, "flashback:430.000", {"from_game_time_s": 440.0, "to_game_time_s": 430.0}),
                ("race_finished", 1, 5, 618.0, 678.0, "native:CHQF", {"native_code": "CHQF"}),
            ]
            for ev_type, prio, lap_no, created_at, valid_until, dkey, payload in events_rows:
                conn.execute(
                    """
                    INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, game_time_s, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, ev_type, prio, lap_no, created_at, valid_until, dkey, created_at - 20.0, json.dumps(payload)),
                )

            session_state = SessionState(
                game_id="f1_25",
                session_uid="5177226225608073412",
                session_type=SessionType.RACE,
                track_name="Sakhir",
                total_laps=5,
                session_time_left_s=6740.0,
                track_length_m=track_length_m,
            )
            standings_state = StandingsState(player_car_index=19, entries=standings_entries)
            domain_payloads = {
                "session": session_state.to_dict(),
                "standings": standings_state.to_dict(),
                **last_sample_payload,
            }
            for domain, payload in domain_payloads.items():
                conn.execute(
                    """
                    INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                    VALUES (?, ?, ?, 620.0, 300)
                    """,
                    (sid, domain, json.dumps(payload)),
                )

            conn.execute(
                """
                INSERT INTO heartbeat (id, updated_at, game_id, status)
                VALUES (1, 648.0, 'f1_25', 'stopped')
                """
            )
    finally:
        conn.close()


class FullRaceDatabaseTests(unittest.TestCase):
    """Self-contained verification across all 11 tools on a 5-lap race DB and derived slices."""

    def test_all_tools_and_cli_against_finished_five_lap_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "race_5laps.db"
            _build_five_lap_race_db(db_path, wing_damage_fr_pct=17.0)

            conn = connect_db(db_path)
            try:
                clock = FakeClock(initial=620.0)
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as harness:
                    self.assertEqual(len(harness.list_tools("canonical")), 14)

                    caps_res = harness.call("get_capabilities")
                    self.assertTrue(caps_res.available)
                    assert caps_res.data is not None
                    self.assertEqual(caps_res.data["counts"]["native"], 73)
                    self.assertEqual(len(caps_res.data["available_tools"]), 14)
                    self.assertEqual(len(caps_res.data["supported_event_types"]), 21)
                    self.assertEqual(caps_res.data["telemetry"]["heartbeat_status"], "stopped")
                    self.assertTrue(caps_res.data["telemetry"]["telemetry_stale"])

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    self.assertAlmostEqual(summary.data_age or 0.0, 0.0, places=3)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["track"], "Sakhir")
                    self.assertEqual(summary.data["session"]["current_lap"], 5)
                    self.assertEqual(summary.data["session"]["total_laps"], 5)
                    self.assertEqual(summary.data["position_and_gaps"]["position"], 1)
                    self.assertIsNone(summary.data["position_and_gaps"]["car_ahead"])
                    self.assertEqual(summary.data["position_and_gaps"]["car_behind"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(summary.data["strategy"]["wing_damage_fr_pct"], 17.0, places=1)

                    tyres = harness.call("get_tyre_status")
                    self.assertTrue(tyres.available)
                    self.assertAlmostEqual(tyres.data_age or 0.0, 0.0, places=3)
                    assert tyres.data is not None
                    self.assertEqual(tyres.data["compound"], "soft")
                    self.assertEqual(tyres.data["actual_compound"], "C3")
                    self.assertEqual(tyres.data["age_laps"], 5)
                    self.assertEqual(tyres.data["wear_summary"]["max_wear_corner"], "rl")
                    self.assertAlmostEqual(tyres.data["wear_summary"]["max_wear_pct"], 10.0, places=2)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["wear_rate_pct_per_lap"], 1.985, places=2)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["estimated_laps_to_cliff"], 32.7, places=1)

                    fuel = harness.call("get_fuel_status")
                    self.assertTrue(fuel.available)
                    assert fuel.data is not None
                    self.assertAlmostEqual(fuel.data["fuel_in_tank_kg"], 5.8, places=3)
                    self.assertAlmostEqual(fuel.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel.data["burn_sample_laps"], 3)
                    self.assertEqual(fuel.data["race_laps_remaining"], 0.0)
                    self.assertFalse(fuel.data["pit_needed_for_fuel"])

                    lb = harness.call("get_leaderboard", {"top_n": 5, "around_player": 2})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(lb.data["total_cars"], 20)
                    self.assertEqual(lb.data["entries"][0]["driver_name"], "HenryShao")
                    self.assertEqual(lb.data["entries"][1]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(lb.data["entries"][1]["gap_to_leader_s"], 19.5, places=3)

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertTrue(gap_ahead.data["is_leader"])
                    self.assertEqual(gap_ahead.data["gap_s"], 0.0)

                    gap_behind = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_behind.available)
                    assert gap_behind.data is not None
                    self.assertEqual(gap_behind.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_behind.data["gap_s"], 19.5, places=3)

                    gap_p5 = harness.call("get_gap_to", {"target": "P5"})
                    self.assertTrue(gap_p5.available)
                    assert gap_p5.data is not None
                    self.assertEqual(gap_p5.data["target"]["driver_name"], "TheBearMan")

                    gap_name = harness.call("get_gap_to", {"target": "waffle"})
                    self.assertTrue(gap_name.available)
                    assert gap_name.data is not None
                    self.assertEqual(gap_name.data["target"]["position"], 6)
                    self.assertEqual(gap_name.data["target"]["driver_name"], "Waffle")

                    recent_all = harness.call("get_recent_events", {"n": 20})
                    self.assertTrue(recent_all.available)
                    self.assertAlmostEqual(recent_all.data_age or 0.0, 0.0, places=3)
                    assert recent_all.data is not None
                    self.assertEqual(recent_all.data["count"], 7)

                    recent_fb = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb.available)
                    assert recent_fb.data is not None
                    self.assertEqual(recent_fb.data["count"], 3)

                    recent_lap3 = harness.call("get_recent_events", {"n": 20, "since_lap": 3})
                    self.assertTrue(recent_lap3.available)
                    assert recent_lap3.data is not None
                    self.assertEqual(recent_lap3.data["count"], 3)

                    ev_types = harness.call("get_event_types")
                    self.assertTrue(ev_types.available)
                    assert ev_types.data is not None
                    self.assertEqual(ev_types.data["count"], 21)

                    sub_dmg = harness.call("subscribe", {"event_type": "car_damage"})
                    self.assertTrue(sub_dmg.available)
                    assert sub_dmg.data is not None
                    self.assertTrue(sub_dmg.data["currently_active"])
                    self.assertIn("17%", sub_dmg.data["active_state"])

                    unsub_wx = harness.call("unsubscribe", {"event_type": "weather_change"})
                    self.assertTrue(unsub_wx.available)
                    assert unsub_wx.data is not None
                    self.assertFalse(unsub_wx.data["subscribed"])

                    mute_y = harness.call("mute_for", {"event_type": "yellow_flag", "laps": 2})
                    self.assertTrue(mute_y.available)
                    assert mute_y.data is not None
                    self.assertEqual(mute_y.data["muted_until_lap"], 7)

                    unsub_mandatory = harness.call("unsubscribe", {"event_type": "race_finished"})
                    self.assertFalse(unsub_mandatory.available)

                    polled = harness.poll_events()
                    self.assertEqual([ev.type for ev in polled], ["race_finished"])
            finally:
                conn.close()

            # Verify car_damage active_state is False when wing damage is zero
            undamaged_db = Path(tmp) / "race_undamaged.db"
            _build_five_lap_race_db(undamaged_db, wing_damage_fr_pct=0.0)
            conn_clean = connect_db(undamaged_db)
            try:
                with LocalHarness.from_db(conn_clean, clock=FakeClock(620.0)) as clean_harness:
                    sub_clean = clean_harness.call("subscribe", {"event_type": "car_damage"})
                    self.assertTrue(sub_clean.available)
                    assert sub_clean.data is not None
                    self.assertFalse(sub_clean.data["currently_active"])
            finally:
                conn_clean.close()

            cfg_path = Path(tmp) / "harness.yaml"
            cfg_path.write_text(
                f'db:\n  path: "{db_path.as_posix()}"\n',
                encoding="utf-8",
            )

            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--as-of-latest", "--json", "call", "get_race_summary"])
                self.assertEqual(rc, 0)
                cli_summary = json.loads(stdout.getvalue())
                self.assertTrue(cli_summary["available"])
                self.assertAlmostEqual(cli_summary["data_age"], 0.0, places=3)

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--as-of-latest", "--json", "events"])
                self.assertEqual(rc, 0)
                cli_events = json.loads(stdout.getvalue())
                self.assertEqual([ev["type"] for ev in cli_events], ["race_finished"])

    def test_derived_midrace_slices_yellow_p16_lap2_p2_and_lap4_p1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            _build_five_lap_race_db(src_db)

            # Slice 1: Lap 1 yellow flag (sample_id=25, t=70.0s, P16)
            yellow_db = tmp_path / "slice_yellow.db"
            y_ts = derive_midrace_db(src_db, yellow_db, target_sample_id=25)
            conn_y = connect_db(yellow_db)
            try:
                with LocalHarness.from_db(conn_y, clock=FakeClock(y_ts + 0.05), initial_cursor=0) as h_y:
                    sub_y = h_y.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_y.available)
                    assert sub_y.data is not None
                    self.assertTrue(sub_y.data["currently_active"])
                    self.assertIn("yellow", (sub_y.data["active_state"] or "").lower())

                    gap_a = h_y.call("get_gap_to", {"target": "ahead"})
                    gap_b = h_y.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertEqual(gap_a.data["target"]["position"], 15)
                    self.assertEqual(gap_b.data["target"]["position"], 17)
                    self.assertAlmostEqual(gap_a.data["gap_s"], 0.8, places=2)
                    self.assertAlmostEqual(gap_b.data["gap_s"], 0.8, places=2)

                    self.assertEqual(
                        [ev.type for ev in h_y.poll_events()],
                        ["low_fuel", "flashback", "yellow_flag"],
                    )
            finally:
                conn_y.close()

            # Slice 2: Early Lap 2 (sample_id=69, t=158.0s, P2 chasing EJ Drifts, unexpired drs_state_changed)
            lap2_db = tmp_path / "slice_lap2.db"
            l2_ts = derive_midrace_db(src_db, lap2_db, target_sample_id=69)
            conn_l2 = connect_db(lap2_db)
            try:
                with LocalHarness.from_db(conn_l2, clock=FakeClock(l2_ts + 0.1), initial_cursor=0) as h_l2:
                    summary = h_l2.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["current_lap"], 2)
                    self.assertEqual(summary.data["position_and_gaps"]["position"], 2)
                    self.assertFalse(summary.data["telemetry"]["telemetry_stale"])

                    gap_a = h_l2.call("get_gap_to", {"target": "ahead"})
                    gap_b = h_l2.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertFalse(gap_a.data.get("is_leader", False))
                    self.assertEqual(gap_a.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_a.data["gap_s"], 1.85, places=2)
                    self.assertEqual(gap_b.data["target"]["driver_name"], "Costadragon")
                    self.assertAlmostEqual(gap_b.data["gap_s"], 2.40, places=2)

                    self.assertEqual([ev.type for ev in h_l2.poll_events()], ["drs_state_changed"])
            finally:
                conn_l2.close()

            # Slice 3: Mid-Lap 4 (sample_id=210, t=440.0s, P1 live running metrics)
            lap4_db = tmp_path / "slice_lap4.db"
            l4_ts = derive_midrace_db(src_db, lap4_db, target_sample_id=210)
            conn_l4 = connect_db(lap4_db)
            try:
                with LocalHarness.from_db(conn_l4, clock=FakeClock(l4_ts + 0.05), initial_cursor=0) as h_l4:
                    fuel = h_l4.call("get_fuel_status")
                    self.assertTrue(fuel.available)
                    assert fuel.data is not None
                    self.assertAlmostEqual(fuel.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel.data["burn_sample_laps"], 2)
                    self.assertGreater(fuel.data["race_laps_remaining"], 1.0)
                    self.assertFalse(fuel.data["pit_needed_for_fuel"])
                    self.assertFalse(fuel.data["telemetry"]["telemetry_stale"])

                    tyres = h_l4.call("get_tyre_status")
                    self.assertTrue(tyres.available)
                    assert tyres.data is not None
                    self.assertEqual(tyres.data["lap"], 4)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["wear_rate_pct_per_lap"], 2.007, places=2)
                    self.assertGreater(tyres.data["wear_summary"]["estimated_laps_to_cliff"], 30.0)

                    for tool_def in h_l4.list_tools():
                        name = tool_def["name"]
                        args = {}
                        if name == "subscribe":
                            args = {"event_type": "yellow_flag"}
                        elif name == "unsubscribe":
                            args = {"event_type": "weather_change"}
                        elif name == "mute_for":
                            args = {"event_type": "yellow_flag", "laps": 1}
                        res = h_l4.call(name, args)
                        self.assertTrue(res.available, msg=f"{name} failed: {res.reason}")
            finally:
                conn_l4.close()


class IncrementalSessionSimulationTests(unittest.TestCase):
    """Multi-stage incremental simulation tests from an empty DB across a race timeline."""

    def test_incremental_simulation_across_full_race_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            sim_db = tmp_path / "sim_5laps.db"
            _build_five_lap_race_db(src_db)

            with IncrementalDbSimulator(src_db, sim_db) as sim:
                with LocalHarness.from_db(
                    sim.conn,
                    clock=sim.clock,
                    initial_cursor=0,
                    stale_threshold_s=5.0,
                    heartbeat_timeout_s=5.0,
                ) as harness:
                    # Stage 0 (pre-session, t=5.0s): empty DB
                    sim.set_clock(5.0)
                    self.assertEqual(len(harness.list_tools()), 14)
                    pre_sum = harness.call("get_race_summary")
                    self.assertFalse(pre_sum.available)
                    self.assertIn("No active telemetry session", pre_sum.reason or "")
                    self.assertFalse(harness.call("get_fuel_status").available)
                    self.assertEqual(harness.poll_events(), [])

                    # Stage 1 (Lap 1 early, t=45.0s): low_fuel emitted; 0 completed laps
                    sim.advance_to(45.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["low_fuel"])
                    self.assertEqual(harness.poll_events(), [])
                    fuel_s1 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s1.available)
                    assert fuel_s1.data is not None
                    self.assertEqual(fuel_s1.data["burn_sample_laps"], 0)
                    tyre_s1 = harness.call("get_tyre_status")
                    self.assertTrue(tyre_s1.available)
                    assert tyre_s1.data is not None
                    self.assertEqual(tyre_s1.data["age_laps"], 0)

                    # Stage 2 (Lap 1 incident, t=70.0s): P16 under yellow flag + mute flashbacks for 3 laps
                    sim.advance_to(70.0)
                    self.assertEqual(
                        [ev.type for ev in harness.poll_events()],
                        ["flashback", "yellow_flag"],
                    )
                    gap_a = harness.call("get_gap_to", {"target": "ahead"})
                    gap_b = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertEqual(gap_a.data["target"]["position"], 15)
                    self.assertEqual(gap_b.data["target"]["position"], 17)

                    lb = harness.call("get_leaderboard", {"top_n": 3, "around_player": 1})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(
                        [e["position"] for e in lb.data["entries"]],
                        [1, 2, 3, 15, 16, 17],
                    )

                    sub_y = harness.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_y.available)
                    assert sub_y.data is not None
                    self.assertTrue(sub_y.data["currently_active"])

                    mute_fb = harness.call("mute_for", {"event_type": "flashback", "laps": 3})
                    self.assertTrue(mute_fb.available)
                    assert mute_fb.data is not None
                    self.assertEqual(mute_fb.data["muted_until_lap"], 4)

                    # Stage 3 (Lap 2, t=158.0s): Lap 1 completed (1.60 kg/lap); P2; DRS enabled
                    sim.advance_to(158.0)
                    fuel_s3 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s3.available)
                    assert fuel_s3.data is not None
                    self.assertEqual(fuel_s3.data["burn_sample_laps"], 1)
                    self.assertAlmostEqual(fuel_s3.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["drs_state_changed"])

                    # Stage 4 (Lap 3, t=345.0s): Laps 1-2 completed; Lap 3 flashback muted by EventFeed
                    sim.advance_to(345.0)
                    self.assertEqual(harness.poll_events(), [])
                    recent_fb_s4 = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb_s4.available)
                    assert recent_fb_s4.data is not None
                    self.assertEqual(recent_fb_s4.data["count"], 2)

                    fuel_s4 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s4.available)
                    assert fuel_s4.data is not None
                    self.assertAlmostEqual(fuel_s4.data["burn_per_lap_kg"], 1.6, places=3)

                    tyre_s4 = harness.call("get_tyre_status")
                    self.assertTrue(tyre_s4.available)
                    assert tyre_s4.data is not None
                    self.assertEqual(tyre_s4.data["lap"], 3)
                    self.assertGreater(tyre_s4.data["wear_summary"]["wear_rate_pct_per_lap"], 1.8)

                    # Stage 5 (Mid-Lap 4, t=465.0s): mute expires at lap 4 -> flashback delivered
                    sim.advance_to(465.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["flashback"])
                    recent_fb_s5 = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb_s5.available)
                    assert recent_fb_s5.data is not None
                    self.assertEqual(recent_fb_s5.data["count"], 3)

                    ev_types = harness.call("get_event_types")
                    self.assertTrue(ev_types.available)
                    assert ev_types.data is not None
                    by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                    self.assertFalse(by_type["flashback"]["currently_muted"])

                    # Stage 6 (Telemetry stall, +7.0s): synthesized telemetry_lost and stale summary
                    sim.advance_clock_only(7.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["telemetry_lost"])
                    stalled_sum = harness.call("get_race_summary")
                    self.assertTrue(stalled_sum.available)
                    assert stalled_sum.data is not None
                    self.assertTrue(stalled_sum.data["telemetry"]["telemetry_stale"])
                    self.assertGreater(stalled_sum.data_age or 0.0, 5.0)

                    # Stage 7 (Recovery & Chequered Flag, t=620.0s + finish_session)
                    sim.advance_to(620.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["race_finished"])
                    fuel_s7 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s7.available)
                    assert fuel_s7.data is not None
                    self.assertFalse(fuel_s7.data["telemetry"]["telemetry_stale"])
                    self.assertAlmostEqual(fuel_s7.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel_s7.data["race_laps_remaining"], 0.0)

                    gap_end = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_end.available)
                    assert gap_end.data is not None
                    self.assertEqual(gap_end.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_end.data["gap_s"], 19.5, places=3)

                    sim.finish_session()
                    cap_end = harness.call("get_capabilities")
                    self.assertTrue(cap_end.available)
                    assert cap_end.data is not None
                    self.assertEqual(cap_end.data["telemetry"]["heartbeat_status"], "stopped")

    def test_simulate_db_cli_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            out_db = tmp_path / "sim_out.db"
            _build_five_lap_race_db(src_db)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = simulate_db_cli([str(src_db), "--out", str(out_db), "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(stdout.getvalue())
            stages = {s["stage"]: s for s in report["stages"]}
            self.assertFalse(stages["pre_session"]["tools"]["get_race_summary"]["available"])
            self.assertTrue(stages["lap1_start"]["tools"]["get_fuel_status"]["available"])
            self.assertIn("telemetry_lost", stages["telemetry_stall"]["polled_events"])
            self.assertIn("race_finished", stages["race_finish"]["polled_events"])
            self.assertTrue(out_db.exists())


class LapTimesToolTests(unittest.TestCase):
    def test_get_lap_times_all_last_n_sectors_and_positions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lap_tool.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                _seed_synthetic_session(
                    conn,
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "own_car.current_lap": Provenance.NATIVE,
                    },
                )
                with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                    # 0 laps yet -> available=True with empty list
                    empty_res = harness.call("get_lap_times", {})
                    self.assertTrue(empty_res.available)
                    assert empty_res.data is not None
                    self.assertEqual(empty_res.data["completed_laps"], 0)
                    self.assertEqual(empty_res.data["valid_laps"], 0)
                    self.assertIsNone(empty_res.data["best_lap_time_ms"])
                    self.assertEqual(empty_res.data["laps"], [])

                    with conn:
                        conn.executemany(
                            """
                            INSERT INTO laps (
                                session_id, lap_number, driver_car_index, lap_time_ms,
                                sector1_ms, sector2_ms, sector3_ms, compound,
                                fuel_start_kg, fuel_end_kg, is_valid, recorded_at,
                                completed_game_time_s, position_start, position_end
                            ) VALUES (1, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (1, 78432, 26000, 27000, 25432, "soft", 30.0, 28.4, 1, 80.0, 78.4, 12, 10),
                                (2, 76100, 25100, 26000, 25000, "soft", 28.4, 26.8, 0, 156.0, 154.5, 10, 9),
                                (3, 77900, None, None, None, "medium", 26.8, 25.2, 1, 234.0, 232.4, 9, 9),
                                (4, 58432, 19000, 20000, 19432, "medium", 25.2, 23.7, 1, 293.0, 291.0, 9, 7),
                            ],
                        )

                    all_res = harness.call("get_lap_times", {})
                    self.assertTrue(all_res.available)
                    assert all_res.data is not None
                    self.assertEqual(all_res.data["completed_laps"], 4)
                    self.assertEqual(all_res.data["valid_laps"], 3)
                    self.assertEqual(all_res.data["best_lap_number"], 4)
                    self.assertEqual(all_res.data["best_lap_time_ms"], 58432)
                    self.assertEqual(all_res.data["best_lap_time"], "58.432")
                    laps = all_res.data["laps"]
                    self.assertEqual([l["lap_number"] for l in laps], [1, 2, 3, 4])

                    self.assertEqual(laps[0]["lap_time"], "1:18.432")
                    self.assertEqual(laps[0]["position_delta"], 2)
                    self.assertAlmostEqual(laps[0]["fuel_used_kg"], 1.6, places=3)
                    self.assertFalse(laps[0]["is_personal_best"])
                    self.assertEqual(laps[0]["delta_to_best_ms"], 78432 - 58432)
                    self.assertIn("sectors", laps[0])
                    self.assertEqual(laps[0]["sectors"]["sector1"], "26.000")

                    # Invalid lap 2 stays faster in raw ms but is NOT session personal best
                    self.assertFalse(laps[1]["is_valid"])
                    self.assertFalse(laps[1]["is_personal_best"])

                    # Lap 3 has no sectors -> omits "sectors" key cleanly
                    self.assertNotIn("sectors", laps[2])
                    self.assertEqual(laps[2]["position_delta"], 0)
                    self.assertEqual(laps[2]["delta_to_prev_ms"], 77900 - 76100)

                    # Lap 4 is PB
                    self.assertTrue(laps[3]["is_personal_best"])
                    self.assertEqual(laps[3]["delta_to_best_ms"], 0)
                    self.assertEqual(laps[3]["delta_to_prev_ms"], 58432 - 77900)

                    # last_n slices output while preserving session-wide PB & deltas
                    tail_res = harness.call("get_lap_times", {"last_n": 2})
                    self.assertTrue(tail_res.available)
                    assert tail_res.data is not None
                    self.assertEqual(tail_res.data["completed_laps"], 4)
                    self.assertEqual([l["lap_number"] for l in tail_res.data["laps"]], [3, 4])
                    self.assertEqual(tail_res.data["laps"][0]["delta_to_prev_ms"], 77900 - 76100)

                    # Invalid last_n arguments -> unavailable
                    for bad in (0, -1, True, "2"):
                        bad_res = harness.call("get_lap_times", {"last_n": bad})
                        self.assertFalse(bad_res.available)
            finally:
                conn.close()


class ErsToolTests(unittest.TestCase):
    def test_get_ers_status_f1_25_f1_26_and_capability_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. F1 25 session -> player ERS status + compact summary snippet
            db25 = Path(tmp) / "ers_25.db"
            conn25 = connect_db(db25)
            try:
                apply_migrations(conn25)
                caps25 = F1_25_SPEC.build_decoder().capabilities()
                _seed_synthetic_session(conn25, game_id="f1_25", capabilities=caps25)
                own25 = OwnCarState(
                    position=4,
                    current_lap=12,
                    ers_deploy_mode="overtake",
                    ers_store_energy_j=2_600_000.0,
                    ers_max_store_energy_j=4_000_000.0,
                    ers_harvested_mguk_j=1_000_000.0,
                    ers_harvested_mguh_j=500_000.0,
                    ers_deployed_this_lap_j=1_200_000.0,
                    ers_max_deploy_per_lap_j=4_000_000.0,
                )
                with conn25:
                    conn25.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, 'own_car', ?, 120.0, 1)",
                        (json.dumps(own25.to_dict()),),
                    )
                    conn25.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_25', 'running')"
                    )
                with LocalHarness.from_db(conn25, clock=FakeClock(initial=120.5)) as h25:
                    self.assertIn("get_ers_status", [t["name"] for t in h25.list_tools()])
                    ers_res = h25.call("get_ers_status", {})
                    self.assertTrue(ers_res.available)
                    assert ers_res.data is not None
                    self.assertEqual(ers_res.data["store_pct"], 65.0)
                    self.assertEqual(ers_res.data["store_energy_mj"], 2.6)
                    self.assertEqual(ers_res.data["deploy_mode"], "overtake")
                    self.assertEqual(ers_res.data["deployed_this_lap_mj"], 1.2)
                    self.assertEqual(ers_res.data["deploy_remaining_this_lap_mj"], 2.8)
                    self.assertEqual(ers_res.data["deploy_remaining_this_lap_pct"], 70.0)
                    self.assertEqual(ers_res.data["harvested_mguk_mj"], 1.0)
                    self.assertEqual(ers_res.data["harvested_mguh_mj"], 0.5)
                    self.assertEqual(ers_res.data["harvested_total_mj"], 1.5)
                    self.assertNotIn("harvest_limit_per_lap_mj", ers_res.data)
                    self.assertNotIn("overtake_available", ers_res.data)

                    sum_res = h25.call("get_race_summary", {})
                    self.assertTrue(sum_res.available)
                    assert sum_res.data is not None
                    self.assertEqual(
                        sum_res.data["ers"],
                        {"available": True, "store_pct": 65.0, "deploy_mode": "overtake"},
                    )
            finally:
                conn25.close()

            # 2. F1 26 session -> includes harvest limit & overtake status
            db26 = Path(tmp) / "ers_26.db"
            conn26 = connect_db(db26)
            try:
                apply_migrations(conn26)
                _seed_synthetic_session(
                    conn26,
                    game_id="f1_26",
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "own_car.ers_store_energy_j": Provenance.NATIVE,
                    },
                )
                own26 = OwnCarState(
                    position=1,
                    current_lap=5,
                    ers_deploy_mode="boost",
                    ers_store_energy_j=3_600_000.0,
                    ers_max_store_energy_j=4_000_000.0,
                    ers_harvested_mguk_j=2_000_000.0,
                    ers_harvested_mguh_j=1_500_000.0,
                    ers_deployed_this_lap_j=800_000.0,
                    ers_max_deploy_per_lap_j=4_000_000.0,
                    ers_harvest_limit_per_lap_j=8_500_000.0,
                    overtake_available=True,
                    overtake_active=False,
                )
                with conn26:
                    conn26.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, 'own_car', ?, 120.0, 1)",
                        (json.dumps(own26.to_dict()),),
                    )
                    conn26.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_26', 'running')"
                    )
                with LocalHarness.from_db(conn26, clock=FakeClock(initial=120.5)) as h26:
                    res26 = h26.call("get_ers_status", {})
                    self.assertTrue(res26.available)
                    assert res26.data is not None
                    self.assertEqual(res26.data["harvest_limit_per_lap_mj"], 8.5)
                    self.assertEqual(res26.data["harvest_remaining_this_lap_mj"], 5.0)
                    self.assertIs(res26.data["overtake_available"], True)
                    self.assertIs(res26.data["overtake_active"], False)
                    sum26 = h26.call("get_race_summary", {})
                    assert sum26.data is not None
                    self.assertIs(sum26.data["ers"]["overtake_available"], True)
            finally:
                conn26.close()

            # 3. Non-ERS game (missing capability) -> hidden from list_tools & unavailable
            db_no = Path(tmp) / "no_ers.db"
            conn_no = connect_db(db_no)
            try:
                apply_migrations(conn_no)
                _seed_synthetic_session(
                    conn_no,
                    game_id="acc",
                    capabilities={"session.session_type": Provenance.NATIVE},
                )
                with LocalHarness.from_db(conn_no, clock=FakeClock(initial=120.0)) as h_no:
                    self.assertNotIn("get_ers_status", [t["name"] for t in h_no.list_tools()])
                    res_no = h_no.call("get_ers_status", {})
                    self.assertFalse(res_no.available)
                    sum_no = h_no.call("get_race_summary", {})
                    assert sum_no.data is not None
                    self.assertFalse(sum_no.data["ers"]["available"])
            finally:
                conn_no.close()

    def test_position_changed_subscription_presets_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for stype, expected in (
                (SessionType.RACE, True),
                (SessionType.QUALIFYING, True),
                (SessionType.PRACTICE, False),
            ):
                db_path = Path(tmp) / f"pos_{stype.value}.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    _seed_synthetic_session(
                        conn,
                        session_type=stype,
                        capabilities={
                            "session.session_type": Provenance.NATIVE,
                            "own_car.position": Provenance.NATIVE,
                        },
                    )
                    with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                        ev_types = harness.call("get_event_types", {})
                        self.assertTrue(ev_types.available)
                        assert ev_types.data is not None
                        by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                        self.assertIs(by_type["position_changed"]["subscribed"], expected)

                        if expected:
                            unsub = harness.call("unsubscribe", {"event_type": "position_changed"})
                            self.assertTrue(unsub.available)
                            self.assertIs(unsub.data["subscribed"], False)
                            sub = harness.call("subscribe", {"event_type": "position_changed"})
                            self.assertTrue(sub.available)
                            self.assertIs(sub.data["subscribed"], True)
                            mute = harness.call("mute_for", {"event_type": "position_changed", "laps": 2})
                            self.assertTrue(mute.available)
                            self.assertEqual(mute.data["muted_for_laps"], 2)
                finally:
                    conn.close()

    def test_pit_event_subscription_presets_and_active_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for stype, expected in (
                (SessionType.RACE, True),
                (SessionType.QUALIFYING, False),
                (SessionType.PRACTICE, False),
            ):
                db_path = Path(tmp) / f"pit_{stype.value}.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    _seed_synthetic_session(
                        conn,
                        session_type=stype,
                        capabilities={
                            "session.session_type": Provenance.NATIVE,
                            "own_car.in_pits": Provenance.NATIVE,
                        },
                        own_car=OwnCarState(current_lap=5, position=6, in_pits=True),
                    )
                    with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                        ev_types = harness.call("get_event_types", {})
                        self.assertTrue(ev_types.available)
                        assert ev_types.data is not None
                        by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                        for ev_name in ("pit_entry", "pit_exit"):
                            self.assertTrue(by_type[ev_name]["supported"])
                            self.assertIs(by_type[ev_name]["subscribed"], expected)
                            sub = harness.call("subscribe", {"event_type": ev_name})
                            self.assertTrue(sub.available)
                            self.assertIs(sub.data["subscribed"], True)
                            self.assertIs(sub.data["currently_active"], True)
                            self.assertIn("pit lane", sub.data["active_state"])
                            mute = harness.call("mute_for", {"event_type": ev_name, "laps": 2})
                            self.assertTrue(mute.available)
                            self.assertEqual(mute.data["muted_for_laps"], 2)
                            unsub = harness.call("unsubscribe", {"event_type": ev_name})
                            self.assertTrue(unsub.available)
                            self.assertIs(unsub.data["subscribed"], False)
                finally:
                    conn.close()


class TrackMapToolTests(unittest.TestCase):
    def test_track_map_traffic_wraparound_lapped_cars_and_hazards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "track_map.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                _seed_synthetic_session(
                    conn,
                    game_id="f1_25",
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "standings.entries": Provenance.NATIVE,
                    },
                )
                sess_state = SessionState(
                    game_id="f1_25",
                    session_uid="tm-1",
                    session_type=SessionType.RACE,
                    track_name="Silverstone",
                    total_laps=20,
                    track_length_m=6000.0,
                )
                own_state = OwnCarState(
                    position=5,
                    current_lap=10,
                    lap_distance_m=5700.0,
                    sector=3,
                    speed_kph=280.0,
                    in_pits=False,
                )
                entries = [
                    # Rival directly ahead across the start/finish line (lap 11, 50m -> +350m ahead, racing_ahead!)
                    DriverStanding(car_index=1, driver_name="P4AcrossLine", position=4, current_lap=11, lap_distance_m=50.0, last_lap_ms=90000, sector=1, tyre_compound="medium"),
                    # Pit-lane car physically 30m ahead -> must be skipped by physical_ahead
                    DriverStanding(car_index=2, driver_name="PitCar", position=6, current_lap=10, lap_distance_m=5730.0, sector=3, in_pits=True, tyre_compound="hard"),
                    # Lapped backmarker physically 120m ahead -> physical_ahead!
                    DriverStanding(car_index=3, driver_name="Backmarker", position=18, current_lap=9, lap_distance_m=5820.0, sector=3, tyre_compound="soft"),
                    # Player at P5, lap 10, 5700m
                    DriverStanding(car_index=0, driver_name="Player", position=5, current_lap=10, lap_distance_m=5700.0, last_lap_ms=90000, sector=3, tyre_compound="medium"),
                    # Leader 90m physically behind player -> lapping_player!
                    DriverStanding(car_index=4, driver_name="LeaderLapping", position=1, current_lap=11, lap_distance_m=5610.0, last_lap_ms=88000, sector=3, tyre_compound="soft"),
                    # Far rival behind on same lap
                    DriverStanding(car_index=5, driver_name="RivalP7", position=7, current_lap=10, lap_distance_m=4200.0, sector=3, tyre_compound="hard"),
                ]
                standings = StandingsState(player_car_index=0, entries=entries)
                flags = FlagsState(
                    flag=FlagType.YELLOW,
                    safety_car=SafetyCarStatus.NONE,
                    sector_flags=(FlagType.YELLOW, FlagType.GREEN, FlagType.YELLOW),
                    marshal_zones=[
                        MarshalZone(start_frac=0.0, flag=FlagType.GREEN),
                        MarshalZone(start_frac=0.10, flag=FlagType.YELLOW),  # 600m..1800m -> 900m ahead of 5700m!
                        MarshalZone(start_frac=0.30, flag=FlagType.GREEN),
                        MarshalZone(start_frac=0.90, flag=FlagType.YELLOW),  # 5400m..6000m -> player is IN ZONE (5700m)
                    ],
                )
                with conn:
                    for dom, payload in (
                        ("session", sess_state.to_dict()),
                        ("own_car", own_state.to_dict()),
                        ("standings", standings.to_dict()),
                        ("flags", flags.to_dict()),
                    ):
                        conn.execute(
                            "INSERT OR REPLACE INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, ?, ?, 120.0, 1)",
                            (dom, json.dumps(payload)),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_25', 'running')"
                    )

                with LocalHarness.from_db(conn, clock=FakeClock(initial=120.5)) as harness:
                    res = harness.call("get_track_map", {})
                    self.assertTrue(res.available)
                    assert res.data is not None
                    self.assertEqual(res.data["track_name"], "Silverstone")
                    self.assertEqual(res.data["player"]["lap_pct"], 95.0)
                    self.assertEqual(res.data["player"]["sector"], 3)

                    pa = res.data["physical_ahead"]
                    self.assertIsNotNone(pa)
                    self.assertEqual(pa["driver_name"], "Backmarker")
                    self.assertEqual(pa["distance_m"], 120.0)
                    self.assertEqual(pa["relation"], "lapped_car")
                    self.assertIs(pa["is_lapped_car"], True)
                    self.assertIs(pa["is_lapping_player"], False)

                    pb = res.data["physical_behind"]
                    self.assertIsNotNone(pb)
                    self.assertEqual(pb["driver_name"], "LeaderLapping")
                    self.assertEqual(pb["distance_m"], 90.0)
                    self.assertEqual(pb["relation"], "lapping_player")
                    self.assertIs(pb["is_lapping_player"], True)

                    by_name = {c["driver_name"]: c for c in res.data["cars"]}
                    self.assertEqual(len(by_name), 6)
                    self.assertEqual(by_name["P4AcrossLine"]["relation"], "racing_ahead")
                    self.assertAlmostEqual(by_name["P4AcrossLine"]["signed_distance_m"], 350.0, places=1)
                    self.assertIs(by_name["PitCar"]["in_pits"], True)

                    hazards = res.data["active_hazards"]
                    self.assertEqual(len(hazards), 2)
                    self.assertIs(hazards[0]["in_zone"], True)
                    self.assertEqual(hazards[0]["distance_ahead_m"], 0.0)
                    self.assertEqual(hazards[0]["zone_index"], 4)
                    self.assertIs(hazards[1]["in_zone"], False)
                    self.assertEqual(hazards[1]["distance_ahead_m"], 900.0)

                    # nearby_only excludes PitCar & trims to nearby on-track window around player
                    near_res = harness.call("get_track_map", {"nearby_only": True})
                    self.assertTrue(near_res.available)
                    assert near_res.data is not None
                    near_names = [c["driver_name"] for c in near_res.data["cars"]]
                    self.assertNotIn("PitCar", near_names)
                    self.assertIn("Backmarker", near_names)
                    self.assertIn("LeaderLapping", near_names)

                    # Fallback to sector_flags when marshal_zones is empty
                    no_zones_flags = FlagsState(
                        flag=FlagType.YELLOW,
                        sector_flags=(FlagType.NONE, FlagType.YELLOW, FlagType.NONE),
                        marshal_zones=[],
                    )
                    with conn:
                        conn.execute(
                            "UPDATE current_state SET payload = ? WHERE session_id = 1 AND domain = 'flags'",
                            (json.dumps(no_zones_flags.to_dict()),),
                        )
                    fb_res = harness.call("get_track_map", {})
                    self.assertTrue(fb_res.available)
                    assert fb_res.data is not None
                    self.assertEqual(len(fb_res.data["active_hazards"]), 1)
                    self.assertIsNone(fb_res.data["active_hazards"][0]["zone_index"])
                    self.assertEqual(fb_res.data["active_hazards"][0]["sector"], 2)
                    self.assertAlmostEqual(fb_res.data["active_hazards"][0]["distance_ahead_m"], 2300.0, places=1)
            finally:
                conn.close()

    def test_f1_26_positive_margin_race_fuel_status_and_subscription(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "f1_26_fuel.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = F1_26_SPEC.build_decoder().capabilities()
                _seed_synthetic_session(
                    conn,
                    session_uid="f126-spa-5l",
                    game_id="f1_26",
                    capabilities=caps,
                    updated_at=200.0,
                    session_state=SessionState(
                        game_id="f1_26",
                        session_uid="f126-spa-5l",
                        session_type=SessionType.RACE,
                        track_name="Spa",
                        total_laps=5,
                        track_length_m=7007.0,
                    ),
                    own_car=OwnCarState(
                        position=1,
                        current_lap=1,
                        lap_distance_m=3153.15,
                    ),
                    fuel=FuelState(
                        fuel_in_tank_kg=15.74,
                        fuel_capacity_kg=110.0,
                        fuel_remaining_laps=7.75,
                        fuel_margin_laps=3.20,
                    ),
                )
                clock = FakeClock(initial=200.5)
                with LocalHarness.from_db(conn, clock=clock) as harness:
                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 7.75, places=2)
                    self.assertAlmostEqual(fuel_res.data["margin_laps"], 3.2, places=2)
                    self.assertEqual(fuel_res.data["margin_laps_provenance"], "native")
                    self.assertIs(fuel_res.data["pit_needed_for_fuel"], False)

                    sub_res = harness.call("subscribe", {"event_type": "low_fuel"})
                    self.assertTrue(sub_res.available)
                    assert sub_res.data is not None
                    self.assertIs(sub_res.data["currently_active"], False)
            finally:
                conn.close()

    def test_negative_margin_fuel_status_respects_f1_no_refueling(self) -> None:
        caps = F1_26_SPEC.build_decoder().capabilities()
        for game_id, expected_refuel, expected_pit_for_fuel in (
            ("f1_26", False, False),
            ("acc", True, True),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / f"{game_id}_neg_fuel.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    _seed_synthetic_session(
                        conn,
                        session_uid=f"{game_id}-neg",
                        game_id=game_id,
                        capabilities=caps,
                        updated_at=200.0,
                        session_state=SessionState(
                            game_id=game_id,
                            session_uid=f"{game_id}-neg",
                            session_type=SessionType.RACE,
                            track_name="Spa",
                            total_laps=10,
                            track_length_m=7004.0,
                        ),
                        own_car=OwnCarState(position=2, current_lap=5, lap_distance_m=1000.0),
                        fuel=FuelState(
                            fuel_in_tank_kg=6.0,
                            fuel_capacity_kg=110.0,
                            fuel_remaining_laps=3.5,
                            fuel_margin_laps=-2.0,
                        ),
                    )
                    clock = FakeClock(initial=200.5)
                    with LocalHarness.from_db(conn, clock=clock) as harness:
                        fuel_res = harness.call("get_fuel_status")
                        self.assertTrue(fuel_res.available)
                        assert fuel_res.data is not None
                        self.assertIs(fuel_res.data["refueling_allowed"], expected_refuel)
                        self.assertIs(fuel_res.data["fuel_saving_needed"], True)
                        self.assertIs(fuel_res.data["pit_needed_for_fuel"], expected_pit_for_fuel)

                        summary_res = harness.call("get_race_summary")
                        self.assertTrue(summary_res.available)
                        assert summary_res.data is not None
                        self.assertIs(summary_res.data["fuel"]["refueling_allowed"], expected_refuel)
                        self.assertIs(summary_res.data["fuel"]["fuel_saving_needed"], True)
                        self.assertIs(summary_res.data["fuel"]["pit_needed_for_fuel"], expected_pit_for_fuel)
                        self.assertIs(summary_res.data["strategy"]["refueling_allowed"], expected_refuel)
                        self.assertIs(summary_res.data["strategy"]["fuel_saving_needed"], True)
                        self.assertIs(summary_res.data["strategy"]["pit_needed_for_fuel"], expected_pit_for_fuel)
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
