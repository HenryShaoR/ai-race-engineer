"""Test helpers moved from test_phase2.py."""

from __future__ import annotations

from pathlib import Path

from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support.f1_packets import F1_25_PACKETS


def build_f1_replay_fixture(rec_path: Path) -> float:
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
            "f1.session": F1_25_PACKETS.pack_session_packet(
                session_uid=4242,
                track_id=11,
                session_type=15,
                total_laps=10,
                track_length_m=5793,
                marshal_zones=[(0.2, marshal_flag)],
                weather=1,
                air_temp_c=24,
                track_temp_c=36,
                rain_chance_pct=5,
            ),
            "f1.participants": F1_25_PACKETS.pack_participants_packet(
                session_uid=4242,
                names={0: "Leclerc", 1: "Norris", 2: "Verstappen"},
                player_car_index=1,
            ),
            "f1.lap_data": F1_25_PACKETS.pack_lap_data_packet(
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
            "f1.motion": F1_25_PACKETS.pack_motion_packet(
                session_uid=4242,
                player_car_index=1,
                cars={1: (-120.5 + lap, 340.25)},
            ),
            "f1.car_telemetry": F1_25_PACKETS.pack_car_telemetry_packet(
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
            "f1.car_status": F1_25_PACKETS.pack_car_status_packet(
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
            "f1.car_damage": F1_25_PACKETS.pack_car_damage_packet(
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
            writer.write_event("f1.event", F1_25_PACKETS.pack_event_packet(ev_code, session_uid=4242, player_car_index=1), timestamp_s=ts, seq=seq)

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


def replay_f1_into(db_path: Path, rec_path: Path) -> None:
    """Replay an F1 recording into ``db_path`` the way the sampler process would."""
    conn = connect_db(db_path)
    apply_migrations(conn)
    buf = ReplayBuffer(rec_path, speed=0.0)
    sampler = Sampler(buffer=buf, decoder=default_registry().get("f1").decoder(), conn=conn,
                      clock=lambda: buf.last_timestamp_s)
    sampler.run_replay()
    sampler.close()
    conn.close()
