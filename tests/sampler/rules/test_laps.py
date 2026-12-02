"""LapRule and lap recording: positions, fastest laps, the final lap and rewinds."""

from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    FlagsState,
    FlagType,
    FuelState,
    NativeCode,
    NativeEvent,
    OwnCarState,
    RewindInfo,
    SessionState,
    SessionType,
    StandingsState,
    TyresState,
)
from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.sampler.buffers.base import RawEvent
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    classify_f1_packet,
)
from racing.sampler.rules.base import EmittedEvent
from racing.sampler.rules.laps import LapRule
from racing.sampler.sampler import Sampler
from racing.sampler.sinks.base import WriteBatch
from racing.sampler.sinks.events import EventSink
from racing.sampler.sinks.laps import LapSink
from tests.support.f1_packets import F1_25_PACKETS, sample_f1_packets


class LapRuleTests(unittest.TestCase):
    def test_lap_positions_and_lap_completed_rule_with_rewind_and_final_lap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lap_rule.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                with conn:
                    sid = conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('lap-rule-1', 'f1_25', 'Spa', 'race', 0.0, '{}')"
                    ).lastrowid

                tracker = ContextTracker()
                lap_sink = LapSink()
                event_sink = EventSink(rules=[LapRule()])
                sess = SessionState(game_id="f1_25", session_uid="lap-rule-1", total_laps=3)

                def _step(
                    ts: float,
                    gt: float,
                    *,
                    lap: int,
                    pos: int,
                    fuel_kg: float,
                    last_ms: int | None,
                    s1: int | None = None,
                    s2: int | None = None,
                    invalid: bool = False,
                    compound: str = "soft",
                    chequered: bool = False,
                    rewind_to: float | None = None,
                ) -> None:
                    frame = CanonicalFrame(
                        timestamp_s=ts,
                        game_time_s=gt,
                        session=sess,
                        own_car=OwnCarState(
                            current_lap=lap,
                            position=pos,
                            last_lap_time_ms=last_ms,
                            sector1_time_ms=s1,
                            sector2_time_ms=s2,
                            current_lap_invalid=invalid,
                        ),
                        fuel=FuelState(fuel_in_tank_kg=fuel_kg),
                        tyres=TyresState(compound=compound),
                        flags=FlagsState(flag=FlagType.CHEQUERED) if chequered else None,
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=ts)] if chequered else [],
                        rewind=(
                            RewindInfo(from_game_time_s=gt, to_game_time_s=rewind_to)
                            if rewind_to is not None
                            else None
                        ),
                    )
                    ctx = tracker.update(frame, session_id=sid)
                    batch = WriteBatch()
                    lap_sink.on_frame(frame, ctx, batch)
                    event_sink.on_frame(frame, ctx, batch)
                    batch.commit(conn)

                # Lap 1: starts P10, ends S2 with sectors, crosses line to Lap 2 in P8 (1:25.000)
                _step(1.0, 10.0, lap=1, pos=10, fuel_kg=20.0, last_ms=0)
                _step(2.0, 60.0, lap=1, pos=9, fuel_kg=19.0, last_ms=0, s1=28000, s2=30000)
                _step(3.0, 85.0, lap=2, pos=8, fuel_kg=18.4, last_ms=85000)

                # Lap 2: incomplete faster PB (82.000) but invalid; we will rewind it away
                _step(4.0, 140.0, lap=2, pos=7, fuel_kg=17.3, last_ms=85000, s1=27000, s2=29000, invalid=True)
                _step(5.0, 167.0, lap=3, pos=6, fuel_kg=16.8, last_ms=82000)

                # Rewind back into Lap 2 before finishing Lap 2 (gt=130.0)
                # The game reports no sectors after the rewind, so the rewound lap has none.
                _step(6.0, 130.0, lap=2, pos=8, fuel_kg=17.5, last_ms=85000, rewind_to=130.0)
                # Re-complete Lap 2 cleanly without sectors (tests sector omission when game omits sectors) in P6, 1:23.500 (new PB!)
                _step(7.0, 168.5, lap=3, pos=6, fuel_kg=16.7, last_ms=83500)

                # Final Lap 3: completes on chequered flag in P5 (59.500)
                _step(8.0, 210.0, lap=3, pos=5, fuel_kg=15.5, last_ms=83500, s1=19000, s2=20000, chequered=True)
                _step(9.0, 228.0, lap=3, pos=5, fuel_kg=15.0, last_ms=59500)

                rows = conn.execute(
                    "SELECT lap_number, lap_time_ms, position_start, position_end, sector1_ms "
                    "FROM laps WHERE session_id = ? ORDER BY lap_number",
                    (sid,),
                ).fetchall()
                self.assertEqual(len(rows), 3)
                self.assertEqual((rows[0]["lap_number"], rows[0]["position_start"], rows[0]["position_end"]), (1, 10, 8))
                self.assertEqual((rows[1]["lap_number"], rows[1]["lap_time_ms"], rows[1]["position_start"], rows[1]["position_end"]), (2, 83500, 8, 6))
                self.assertIsNone(rows[1]["sector1_ms"])
                self.assertEqual((rows[2]["lap_number"], rows[2]["lap_time_ms"], rows[2]["position_start"], rows[2]["position_end"]), (3, 59500, 6, 5))

                ev_rows = conn.execute(
                    "SELECT lap, payload FROM events WHERE session_id = ? AND type = 'lap_completed' ORDER BY id",
                    (sid,),
                ).fetchall()
                self.assertEqual([r["lap"] for r in ev_rows], [1, 2, 3])

                p1 = json.loads(ev_rows[0]["payload"])
                self.assertEqual(p1["lap_time"], "1:25.000")
                self.assertEqual(p1["position_start"], 10)
                self.assertEqual(p1["position_end"], 8)
                self.assertEqual(p1["position_delta"], 2)
                self.assertAlmostEqual(p1["fuel_used_kg"], 1.6, places=3)
                self.assertTrue(p1["is_personal_best"])
                self.assertEqual(p1["delta_to_best_ms"], 0)
                self.assertIsNone(p1["delta_to_prev_ms"])
                self.assertEqual(p1["sectors"]["sector3_ms"], 27000)
                self.assertNotIn("is_final_lap", p1)

                p2 = json.loads(ev_rows[1]["payload"])
                self.assertEqual(p2["lap_time"], "1:23.500")
                self.assertTrue(p2["is_personal_best"])
                self.assertEqual(p2["delta_to_best_ms"], 0)
                self.assertEqual(p2["delta_to_prev_ms"], -1500)
                self.assertNotIn("sectors", p2)

                p3 = json.loads(ev_rows[2]["payload"])
                self.assertEqual(p3["lap_time"], "59.500")
                self.assertTrue(p3["is_personal_best"])
                self.assertEqual(p3["delta_to_prev_ms"], -24000)
                self.assertEqual(p3["position_delta"], 1)
                self.assertIs(p3["is_final_lap"], True)
            finally:
                conn.close()

    def test_lap_rule_distinguishes_session_fastest_lap_and_ftlp_tagging(self) -> None:
        ftlp_details = struct.pack("<Bf", 2, 78.9)
        ev_player = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("FTLP", details=ftlp_details, player_car_index=2),
                timestamp_s=10.0,
                seq=1,
            )
        )
        ev_other = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("FTLP", details=ftlp_details, player_car_index=0),
                timestamp_s=10.0,
                seq=2,
            )
        )
        assert ev_player is not None and ev_other is not None
        self.assertIs(ev_player.payload["is_player"], True)
        self.assertIs(ev_other.payload["is_player"], False)

        rule = LapRule()
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="fl-rule-1", session_type=SessionType.RACE)

        def _eval(
            ts: float,
            lap: int,
            last_ms: int,
            *,
            opp_best_ms: int = 80000,
            native_events: list[NativeEvent] = (),
            rewind_to: float | None = None,
        ) -> list[EmittedEvent]:
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts if rewind_to is None else rewind_to,
                session=sess,
                own_car=OwnCarState(current_lap=lap, last_lap_time_ms=last_ms, position=2),
                standings=StandingsState(
                    player_car_index=0,
                    entries=[
                        DriverStanding(car_index=1, driver_name="Verstappen", position=1, current_lap=lap, last_lap_ms=opp_best_ms, best_lap_ms=opp_best_ms),
                        DriverStanding(car_index=0, driver_name="Player", position=2, current_lap=lap, last_lap_ms=last_ms),
                    ],
                ),
                native_events=list(native_events),
                rewind=RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to) if rewind_to is not None else None,
            )
            return rule.observe(frame, tracker.update(frame))

        # Lap 1 start & end -> no prev_lap_time_ms on Lap 1 so not session fastest
        self.assertEqual(_eval(10.0, 1, 0), [])
        ev_l1 = _eval(95.0, 2, 85000)
        self.assertEqual(len(ev_l1), 1)
        self.assertIs(ev_l1[0].payload["is_personal_best"], True)
        self.assertIs(ev_l1[0].payload["is_session_fastest"], False)

        # Lap 2 at 81.5s beats PB (85.0s) but not opponent (80.0s)
        ev_l2 = _eval(176.5, 3, 81500)
        self.assertEqual(len(ev_l2), 1)
        self.assertIs(ev_l2[0].payload["is_personal_best"], True)
        self.assertIs(ev_l2[0].payload["is_session_fastest"], False)

        # Lap 3 at 79.2s beats opponent's 80.0s -> is_session_fastest=True via standings fallback
        ev_l3 = _eval(255.7, 4, 79200)
        self.assertEqual(len(ev_l3), 1)
        self.assertIs(ev_l3[0].payload["is_personal_best"], True)
        self.assertIs(ev_l3[0].payload["is_session_fastest"], True)

        # Flashback rewind to gt=200.0 (before Lap 3's 79.2s) restores 80.0s benchmark
        self.assertEqual(_eval(258.0, 3, 81500, rewind_to=200.0), [])
        ev_l3_redo = _eval(262.0, 4, 80500)
        self.assertEqual(len(ev_l3_redo), 1)
        self.assertIs(ev_l3_redo[0].payload["is_personal_best"], True)
        self.assertIs(ev_l3_redo[0].payload["is_session_fastest"], False)

        # Lap 4 at 78.9s paired with FTLP(is_player=True) -> is_session_fastest=True
        ev_l4 = _eval(
            340.9,
            5,
            78900,
            native_events=[
                NativeEvent(
                    code=NativeCode.FASTEST_LAP,
                    timestamp_s=340.9,
                    payload={"vehicle_index": 0, "lap_time_s": 78.9, "is_player": True},
                )
            ],
        )
        self.assertEqual(len(ev_l4), 1)
        self.assertIs(ev_l4[0].payload["is_session_fastest"], True)
        self.assertIs(ev_l4[0].payload["is_personal_best"], True)

    def test_final_lap_recorded_after_chequered_flag_and_cooldown_not_duplicated(self) -> None:
        # Unit check on ContextTracker: no false trigger before CHQF, timer wrap triggers once after CHQF
        tracker = ContextTracker()
        sess = SessionState(game_id="f1", session_uid="999")
        # Before CHQF, even a large timer drop on same lap does not mark final lap complete
        ctx0 = tracker.update(
            CanonicalFrame(
                timestamp_s=1.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=65000, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        ctx_pre = tracker.update(
            CanonicalFrame(
                timestamp_s=2.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=10, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertFalse(ctx0.lap_changed)
        self.assertFalse(ctx_pre.lap_changed)

        # Arm chequered flag ~3s before line, then cross finish line via timer wrap (>5000ms drop)
        ctx_chqf = tracker.update(
            CanonicalFrame(
                timestamp_s=3.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=68000, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
                flags=FlagsState(flag=FlagType.CHEQUERED),
                native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=3.0)],
            )
        )
        self.assertFalse(ctx_chqf.lap_changed)

        ctx_finish = tracker.update(
            CanonicalFrame(
                timestamp_s=4.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=16, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertTrue(ctx_finish.lap_changed)
        self.assertEqual(ctx_finish.completed_lap_number, 5)
        self.assertEqual(ctx_finish.last_sector1_ms, 18100)
        self.assertEqual(ctx_finish.last_sector2_ms, 36100)

        ctx_cooldown = tracker.update(
            CanonicalFrame(
                timestamp_s=5.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=16, last_lap_time_ms=71095, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertFalse(ctx_cooldown.lap_changed)

        # End-to-end Sampler + LapSink test when last_lap_time_ms updates at finish line after CHQF
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "final_lap.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                ts_now = 1700000200.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: ts_now)

                steps = [
                    (1700000200.0, dict(session_uid=888, lap=4, sector=2, s1_ms=17900, s2_ms=35800, last_lap_ms=0), False),
                    (1700000201.0, dict(session_uid=888, lap=5, sector=1, s1_ms=18102, s2_ms=0, last_lap_ms=70717), False),
                    (1700000202.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=70717), True),
                    (1700000205.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=71095), False),
                    (1700000206.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=71095), False),
                ]
                for idx, (ts, params, send_chqf) in enumerate(steps):
                    ts_now = ts
                    for payload in sample_f1_packets(**params).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                    if idx == 2:
                        # Early CHQF before finish line must not have recorded Lap 5 or released race_finished yet
                        mid_summary = inspect_database(db_path)
                        self.assertEqual(len(mid_summary["laps"]), 1)
                        self.assertNotIn("race_finished", [e["type"] for e in mid_summary["events"]])

                summary = inspect_database(db_path)
                self.assertEqual(len(summary["laps"]), 2)
                fin_evs = [e for e in summary["events"] if e["type"] == "race_finished"]
                self.assertEqual(len(fin_evs), 1)
                self.assertGreaterEqual(fin_evs[0]["created_at"], 1700000205.0)
                self.assertIs(fin_evs[0]["payload"]["player_finished"], True)
                self.assertIn("lap_completed", [e["type"] for e in summary["events"]])
                lap5 = summary["laps"][1]
                self.assertEqual(lap5["lap_number"], 5)
                self.assertEqual(lap5["lap_time_ms"], 71095)
                self.assertEqual(lap5["sector1_ms"], 18102)
                self.assertEqual(lap5["sector2_ms"], 36163)
                self.assertEqual(lap5["sector3_ms"], 71095 - 18102 - 36163)
            finally:
                buf.close()
                conn.close()
