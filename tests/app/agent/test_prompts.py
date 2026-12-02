"""Game-specific prompts and the proactive prompts for pit and fuel events."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.audio import (
    AudioIO,
    MemoryAudioOutputStream,
)
from racing.app.agent.voice import GeminiLiveBackend
from racing.app.agent.voice.events import format_proactive_event_prompt
from racing.app.harness import LocalHarness
from racing.common.canonical import Provenance
from racing.common.config import RealtimeConfig
from racing.common.db import apply_migrations, connect_db
from tests.support.events import fresh_event
from tests.support.fakes import FakeClock
from tests.support.voice import FakeAudioInputStream, FakeWebSocketTransport


class GamePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_game_specific_prompts_harness_detection_and_f1_26_event_framing(self) -> None:
        from racing.app.agent.prompt import DEFAULT_SYSTEM_PROMPT, build_system_prompt
        from racing.common.games import get_game_prompt

        self.assertEqual(build_system_prompt(), DEFAULT_SYSTEM_PROMPT)
        self.assertIsNone(get_game_prompt("unknown_sim"))

        p26 = build_system_prompt(game_id="f1_26")
        self.assertIn("Straight Mode", p26)
        self.assertIn("Overtake Mode", p26)
        self.assertIn("never say 'DRS'", p26)
        self.assertIn("NEVER tell the driver to pit to refuel", p26)
        self.assertIn("lift-and-coast", p26)

        p25 = build_system_prompt(game_id="f1_25")
        self.assertIn("traditional DRS", p25)
        self.assertIn("NEVER tell the driver to pit to refuel", p25)

        p_auto = build_system_prompt(game_id="f1")
        self.assertIn("Straight Mode", p_auto)
        self.assertIn("NEVER tell the driver to pit to refuel", p_auto)

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "game_prompt_26.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                with LocalHarness.from_db(conn, clock=clock) as empty_h:
                    self.assertIsNone(empty_h.active_game_id())

                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('u26', 'f1_26', 'Madrid', 'race', 490.0, '{}')"
                    )
            finally:
                conn.close()

            with LocalHarness.from_db(db_path, clock=clock) as h26:
                self.assertEqual(h26.active_game_id(), "f1_26")
                out_stream = MemoryAudioOutputStream()
                audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

                def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                    if "setup" in msg:
                        ws.push_incoming({"setupComplete": {}})

                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                    ),
                    h26,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=lambda: FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=h26, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    self.assertIn("Straight Mode", agent.system_prompt)
                    self.assertIn("Boost mode", agent.system_prompt)

                    pmen_prompt = format_proactive_event_prompt(
                        fresh_event(
                            "drs_state_changed",
                            lap=4,
                            created_at=clock.now,
                            valid_until=clock.now + 15.0,
                            payload={"enabled": False, "native_code": "partial_straight_mode_started", "reason": 2},
                        ),
                        h26,
                    )
                    self.assertIn("Partial Straight Mode enabled", pmen_prompt)
                    self.assertIn("Straight Mode terminology", pmen_prompt)

                    oven_prompt = format_proactive_event_prompt(
                        fresh_event(
                            "drs_state_changed",
                            lap=4,
                            created_at=clock.now,
                            valid_until=clock.now + 15.0,
                            payload={"enabled": True, "native_code": "overtake_mode_enabled"},
                        ),
                        h26,
                    )
                    self.assertIn("Overtake Mode enabled", oven_prompt)

    async def test_f1_26_non_2026_regulations_switches_prompt_and_hides_2026_ers_fields(self) -> None:
        from racing.common.canonical import OwnCarState, SessionState

        clock = FakeClock(600.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "non_2026_regs.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.ers_store_energy_j": Provenance.NATIVE.value,
                    }
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('u26-25car', 'f1_26', 'Monza', 'race', 590.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 599.0, 'f1_26', 'running')"
                    )
                    own26 = OwnCarState(
                        position=3,
                        current_lap=4,
                        ers_deploy_mode="boost",
                        ers_store_energy_j=3_000_000.0,
                        ers_max_store_energy_j=4_000_000.0,
                        ers_harvest_limit_per_lap_j=8_500_000.0,
                        overtake_available=True,
                        overtake_active=False,
                        regulations_2026=True,
                    )
                    conn.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                        "VALUES (1, 'own_car', ?, 599.0, 1)",
                        (json.dumps(own26.to_dict()),),
                    )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    self.assertEqual(h.active_game_id(), "f1_26")

                    out_stream = MemoryAudioOutputStream()
                    audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

                    def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                        if "setup" in msg:
                            ws.push_incoming({"setupComplete": {}})

                    backend = GeminiLiveBackend(
                        RealtimeConfig(
                            model="gemini-3.8-live",
                            voice="Orus",
                        ),
                        h,
                        audio_io,
                        api_key="AIza-test",
                        ptt_enabled=True,
                        transport_factory=lambda: FakeWebSocketTransport(on_send=_on_send),
                        clock=clock,
                    )
                    agent = RaceEngineerAgent(harness=h, backend=backend, audio_io=audio_io, clock=clock)
                    async with agent:
                        self.assertIn("Straight Mode", agent.system_prompt)
                        self.assertIn("never say 'DRS'", agent.system_prompt)

                        own25 = OwnCarState(
                            position=3,
                            current_lap=4,
                            ers_deploy_mode="overtake",
                            ers_store_energy_j=3_000_000.0,
                            ers_max_store_energy_j=4_000_000.0,
                            ers_harvest_limit_per_lap_j=None,
                            overtake_available=None,
                            overtake_active=None,
                            regulations_2026=False,
                        )
                        with conn:
                            conn.execute(
                                "UPDATE current_state SET payload = ?, updated_at = ?, seq = 2 "
                                "WHERE session_id = 1 AND domain = 'own_car'",
                                (json.dumps(own25.to_dict()), clock.now),
                            )
                            session25 = SessionState(game_id="f1_26", session_uid="u26", ruleset="f1_25")
                            conn.execute(
                                "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                                "VALUES (1, 'session', ?, ?, 2)",
                                (json.dumps(session25.to_dict()), clock.now),
                            )

                        self.assertEqual(h.active_game_id(), "f1_25")
                        await agent.sync_session()
                        self.assertIn("traditional DRS", agent.system_prompt)
                        self.assertNotIn("never say 'DRS'", agent.system_prompt)

                        ers_res = h.call("get_ers_status", {})
                        self.assertTrue(ers_res.available)
                        assert ers_res.data is not None
                        self.assertEqual(ers_res.data["deploy_mode"], "overtake")
                        self.assertNotIn("overtake_available", ers_res.data)
                        self.assertNotIn("overtake_active", ers_res.data)
                        self.assertNotIn("harvest_limit_per_lap_mj", ers_res.data)
            finally:
                conn.close()

    async def test_pit_entry_and_exit_proactive_prompt_includes_tyres_position_strategy(self) -> None:
        from racing.common.canonical import (
            DriverStanding,
            FuelState,
            OwnCarState,
            SessionState,
            SessionType,
            StandingsState,
            TyreCorner,
            TyresState,
        )

        clock = FakeClock(700.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pit_prompts.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.current_lap": Provenance.NATIVE.value,
                        "own_car.position": Provenance.NATIVE.value,
                        "own_car.in_pits": Provenance.NATIVE.value,
                        "tyres.compound": Provenance.NATIVE.value,
                        "tyres.fl.wear_pct": Provenance.NATIVE.value,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
                        "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
                        "standings.entries": Provenance.NATIVE.value,
                    }
                )
                sess_state = SessionState(
                    game_id="f1_25",
                    session_uid="pit-prompt-1",
                    session_type=SessionType.RACE,
                    track_name="Silverstone",
                    total_laps=20,
                    track_length_m=5891.0,
                )
                own_state = OwnCarState(
                    position=8,
                    current_lap=11,
                    in_pits=False,
                    wing_damage_fl_pct=0.0,
                    wing_damage_fr_pct=0.0,
                )
                tyre_state = TyresState(
                    compound="hard",
                    visual_compound="hard",
                    age_laps=0,
                    fl=TyreCorner(wear_pct=0.5),
                    fr=TyreCorner(wear_pct=0.4),
                    rl=TyreCorner(wear_pct=0.2),
                    rr=TyreCorner(wear_pct=0.2),
                )
                fuel_state = FuelState(fuel_in_tank_kg=18.0, fuel_remaining_laps=10.2)
                standings = StandingsState(
                    player_car_index=0,
                    entries=[
                        DriverStanding(
                            car_index=1,
                            driver_name="Hamilton",
                            position=7,
                            current_lap=11,
                            gap_to_car_ahead_s=1.5,
                            gap_to_leader_s=12.0,
                        ),
                        DriverStanding(
                            car_index=0,
                            driver_name="Player",
                            position=8,
                            current_lap=11,
                            gap_to_car_ahead_s=2.1,
                            gap_to_leader_s=14.1,
                            pit_stops=1,
                        ),
                        DriverStanding(
                            car_index=2,
                            driver_name="Norris",
                            position=9,
                            current_lap=11,
                            gap_to_car_ahead_s=1.4,
                            gap_to_leader_s=15.5,
                        ),
                    ],
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('pit-prompt-1', 'f1_25', 'Silverstone', 'race', 650.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 699.0, 'f1_25', 'running')"
                    )
                    for dom, obj in (
                        ("session", sess_state),
                        ("own_car", own_state),
                        ("tyres", tyre_state),
                        ("fuel", fuel_state),
                        ("standings", standings),
                    ):
                        conn.execute(
                            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                            "VALUES (1, ?, ?, 699.0, 1)",
                            (dom, json.dumps(obj.to_dict())),
                        )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    entry_prompt = format_proactive_event_prompt(
                        fresh_event(
                            "pit_entry",
                            lap=10,
                            created_at=clock.now,
                            valid_until=clock.now + 25.0,
                            payload={"lap": 10, "position": 5, "laps_remaining": 10},
                        ),
                        h,
                    )
                    self.assertIn("[PROACTIVE RADIO CALL", entry_prompt)
                    self.assertIn("entered the pit lane", entry_prompt)
                    self.assertIn('"laps_remaining":9', entry_prompt)
                    self.assertIn('"Hamilton"', entry_prompt)
                    self.assertIn('"pit_stops":1', entry_prompt)

                    exit_prompt = format_proactive_event_prompt(
                        fresh_event(
                            "pit_exit",
                            lap=11,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={
                                "lap": 11,
                                "position": 8,
                                "position_before_pit": 5,
                                "position_delta": -3,
                                "previous_compound": "medium",
                                "tyre_changed": True,
                                "tyres": {"compound": "hard", "age_laps": 0},
                            },
                        ),
                        h,
                    )
                    self.assertIn("[PROACTIVE RADIO CALL", exit_prompt)
                    self.assertIn("exited the pit lane", exit_prompt)
                    self.assertIn("fitted tyres", exit_prompt)
                    self.assertIn("rejoin position", exit_prompt)
                    self.assertIn("remaining race strategy", exit_prompt)
                    self.assertIn('"compound":"hard"', exit_prompt)
                    self.assertIn('"Hamilton"', exit_prompt)
                    self.assertIn('"Norris"', exit_prompt)
                    self.assertIn('"fuel_remaining_laps":10.2', exit_prompt)
            finally:
                conn.close()

    async def test_f1_low_fuel_context_and_proactive_prompt_never_suggests_refuel(self) -> None:
        from racing.app.agent.voice.events import compact_pit_context, format_proactive_event_prompt
        from racing.common.canonical import FuelState, OwnCarState, SessionState, SessionType

        clock = FakeClock(750.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "f1_low_fuel.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.current_lap": Provenance.NATIVE.value,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
                        "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
                    }
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('f1-low-1', 'f1_26', 'Monza', 'race', 700.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 749.0, 'f1_26', 'running')"
                    )
                    sess_state = SessionState(
                        game_id="f1_26",
                        session_uid="f1-low-1",
                        session_type=SessionType.RACE,
                        track_name="Monza",
                        total_laps=20,
                        track_length_m=5793.0,
                    )
                    own_state = OwnCarState(position=4, current_lap=17, in_pits=False)
                    fuel_state = FuelState(
                        fuel_in_tank_kg=3.2,
                        fuel_remaining_laps=2.5,
                        fuel_margin_laps=-1.5,
                    )
                    for dom, obj in (
                        ("session", sess_state),
                        ("own_car", own_state),
                        ("fuel", fuel_state),
                    ):
                        conn.execute(
                            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                            "VALUES (1, ?, ?, 749.0, 1)",
                            (dom, json.dumps(obj.to_dict())),
                        )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    pit_ctx = compact_pit_context(h)
                    assert pit_ctx is not None
                    self.assertNotIn("pit_needed_for_fuel", pit_ctx["strategy"])
                    self.assertIs(pit_ctx["strategy"]["refueling_allowed"], False)
                    self.assertIs(pit_ctx["strategy"]["fuel_saving_needed"], True)

                    low_fuel_prompt = format_proactive_event_prompt(
                        fresh_event(
                            "low_fuel",
                            lap=17,
                            created_at=clock.now,
                            valid_until=clock.now + 20.0,
                            payload={"margin_laps": -1.5, "fuel_remaining_laps": 2.5},
                        ),
                        h,
                    )
                    self.assertIn("NEVER tell the driver to pit to refuel", low_fuel_prompt)
                    self.assertIn("lift-and-coast", low_fuel_prompt)
                    self.assertIn('"refueling_allowed":false', low_fuel_prompt)
                    self.assertIn('"fuel_saving_needed":true', low_fuel_prompt)
            finally:
                conn.close()
