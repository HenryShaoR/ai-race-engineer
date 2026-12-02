"""A finished five-lap race database, and slices of it taken mid-race."""

from __future__ import annotations

import json
from pathlib import Path

from racing.common.canonical import (
    DriverStanding,
    FlagsState,
    FlagType,
    FuelState,
    OwnCarState,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
    TyreCorner,
    TyresState,
    WeatherState,
)
from racing.common.db import apply_migrations, connect_db
from racing.sampler.games.f1.auto import F1_25_SPEC


def build_five_lap_race_db(db_path: Path, *, wing_damage_fr_pct: float = 17.0) -> None:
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
                    aero_damage_pct=wing_damage_fr_pct,  # F1: the worst aero part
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
                ("drs_state_changed", 3, 2, 155.0, 170.0, "native:drs_enabled:2", {"enabled": True, "native_code": "drs_enabled"}),
                ("flashback", 3, 3, 340.0, 355.0, "flashback:310.000", {"from_game_time_s": 320.0, "to_game_time_s": 310.0}),
                ("flashback", 3, 4, 460.0, 475.0, "flashback:430.000", {"from_game_time_s": 440.0, "to_game_time_s": 430.0}),
                ("race_finished", 1, 5, 618.0, 678.0, "native:chequered_flag", {"native_code": "chequered_flag"}),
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
