"""TrackMapService: 1D circular circuit map with physical traffic and hazard marshal zones."""

from __future__ import annotations

import time
from typing import Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.capabilities import (
    enrich_capabilities,
    telemetry_health,
)
from racing.app.harness.services.gap import (
    _resolve_player_entry,
    _resolve_reference_speed_mps,
)
from racing.common.canonical import DomainName, FlagsState, FlagType, Provenance, SafetyCarStatus, StandingsState

_HAZARD_FLAGS = frozenset(
    {FlagType.YELLOW, FlagType.DOUBLE_YELLOW, FlagType.RED, FlagType.BLUE}
)


def _derive_sector(lap_pct: float, reported_sector: int | None) -> int:
    if reported_sector in (1, 2, 3):
        return int(reported_sector)
    return min(3, max(1, int((lap_pct / 100.0) * 3.0) + 1))


def _format_physical_neighbor(
    rec: dict[str, Any],
    distance_m: float,
    ref_speed_mps: float | None,
) -> dict[str, Any]:
    return {
        "driver_name": rec["driver_name"],
        "position": rec["position"],
        "current_lap": rec["current_lap"],
        "distance_m": round(distance_m, 1),
        "estimated_gap_s": round(distance_m / ref_speed_mps, 2) if ref_speed_mps else None,
        "relation": rec["relation"],
        "is_lapped_car": rec["relation"] == "lapped_car",
        "is_lapping_player": rec["relation"] == "lapping_player",
        "lap_pct": rec["lap_pct"],
        "sector": rec["sector"],
        "tyre_compound": rec["tyre_compound"],
    }


def _compact_car_entry(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "position": rec["position"],
        "driver_name": rec["driver_name"],
        "current_lap": rec["current_lap"],
        "lap_pct": rec["lap_pct"],
        "lap_distance_m": rec["lap_distance_m"],
        "sector": rec["sector"],
        "signed_distance_m": rec["signed_distance_m"],
        "relation": rec["relation"],
        "in_pits": rec["in_pits"],
        "is_player": rec["is_player"],
    }


def _build_active_hazards(
    flags: FlagsState | None,
    player_dist: float,
    track_length_m: float,
    ref_speed_mps: float | None,
) -> list[dict[str, Any]]:
    if flags is None:
        return []

    hazards: list[dict[str, Any]] = []
    if flags.marshal_zones:
        zones = flags.marshal_zones
        for idx, zone in enumerate(zones):
            if zone.flag not in _HAZARD_FLAGS:
                continue
            start_frac = max(0.0, min(1.0, float(zone.start_frac)))
            end_frac = (
                max(start_frac, min(1.0, float(zones[idx + 1].start_frac)))
                if idx + 1 < len(zones)
                else 1.0
            )
            start_m = round(start_frac * track_length_m, 1)
            end_m = round(end_frac * track_length_m, 1)
            in_zone = start_m <= player_dist < end_m
            dist_ahead_m = 0.0 if in_zone else round((start_m - player_dist) % track_length_m, 1)
            hazards.append(
                {
                    "zone_index": idx + 1,
                    "flag": zone.flag.value,
                    "sector": min(3, max(1, int(start_frac * 3.0) + 1)),
                    "start_pct": round(start_frac * 100.0, 1),
                    "end_pct": round(end_frac * 100.0, 1),
                    "start_m": start_m,
                    "end_m": end_m,
                    "in_zone": in_zone,
                    "distance_ahead_m": dist_ahead_m,
                    "estimated_time_ahead_s": (
                        round(dist_ahead_m / ref_speed_mps, 2) if ref_speed_mps else None
                    ),
                }
            )
    else:
        for sec_idx, sf in enumerate(flags.sector_flags, start=1):
            if sf not in _HAZARD_FLAGS:
                continue
            start_frac = (sec_idx - 1) / 3.0
            end_frac = sec_idx / 3.0
            start_m = round(start_frac * track_length_m, 1)
            end_m = round(end_frac * track_length_m, 1)
            in_zone = start_m <= player_dist < end_m
            dist_ahead_m = 0.0 if in_zone else round((start_m - player_dist) % track_length_m, 1)
            hazards.append(
                {
                    "zone_index": None,
                    "flag": sf.value,
                    "sector": sec_idx,
                    "start_pct": round(start_frac * 100.0, 1),
                    "end_pct": round(end_frac * 100.0, 1),
                    "start_m": start_m,
                    "end_m": end_m,
                    "in_zone": in_zone,
                    "distance_ahead_m": dist_ahead_m,
                    "estimated_time_ahead_s": (
                        round(dist_ahead_m / ref_speed_mps, 2) if ref_speed_mps else None
                    ),
                }
            )

    hazards.sort(key=lambda h: (h["distance_ahead_m"], h["start_pct"]))
    return hazards


class TrackMapService:
    """Computes a 1D circular circuit map of traffic, physical neighbors, and flag zones."""

    def __init__(
        self,
        repo: RaceRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)

    def get_track_map(self, *, nearby_only: bool = False) -> ToolResult:
        """Return 1D circular positions, physical ahead/behind cars, and active hazard zones."""
        if not isinstance(nearby_only, bool):
            raise ValueError("nearby_only must be a boolean")

        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        if caps.get("standings.entries", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE:
            health = telemetry_health(self._repo, now, self._stale_threshold_s)
            return ToolResult.unavailable(
                "Game does not expose standings telemetry",
                data_age=health["data_age_s"],
            )

        standings_snap = self._repo.current(DomainName.STANDINGS, session.id)
        if (
            standings_snap is None
            or standings_snap.state is None
            or not standings_snap.state.entries
        ):
            health = telemetry_health(
                self._repo,
                now,
                self._stale_threshold_s,
                standings_snap.updated_at if standings_snap is not None else None,
            )
            return ToolResult.unavailable(
                "No standings telemetry received yet",
                data_age=health["data_age_s"],
            )

        standings: StandingsState = standings_snap.state
        health = telemetry_health(
            self._repo, now, self._stale_threshold_s, standings_snap.updated_at
        )
        sess_snap = self._repo.current(DomainName.SESSION, session.id)
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        flags_snap = self._repo.current(DomainName.FLAGS, session.id)
        sess_state = sess_snap.state if sess_snap is not None else None
        own_car = own_snap.state if own_snap is not None else None
        flags = flags_snap.state if flags_snap is not None else None

        track_length_m = sess_state.track_length_m if sess_state is not None else None
        if track_length_m is None or track_length_m <= 0.0:
            return ToolResult.unavailable(
                "Track length telemetry unavailable for track map",
                data_age=health["data_age_s"],
            )

        sorted_entries = sorted(standings.entries, key=lambda e: (e.position, e.car_index))
        player = _resolve_player_entry(sorted_entries, standings, own_car)
        if player is None:
            return ToolResult.unavailable(
                "Player car could not be identified in standings",
                data_age=health["data_age_s"],
            )

        raw_player_dist = (
            own_car.lap_distance_m
            if (own_car is not None and own_car.lap_distance_m is not None)
            else player.lap_distance_m
        )
        if raw_player_dist is None:
            return ToolResult.unavailable(
                "Player track distance unavailable",
                data_age=health["data_age_s"],
            )

        track_len = float(track_length_m)
        player_dist = float(raw_player_dist) % track_len
        player_lap = (
            int(own_car.current_lap)
            if (own_car is not None and own_car.current_lap is not None)
            else int(player.current_lap)
        )
        player_total_dist = max(0, player_lap - 1) * track_len + float(raw_player_dist)
        player_pct = round((player_dist / track_len) * 100.0, 1)
        player_sector = _derive_sector(
            player_pct,
            own_car.sector if (own_car is not None and own_car.sector is not None) else player.sector,
        )
        ref_speed_mps = _resolve_reference_speed_mps(standings, own_car, sess_state)

        records: list[dict[str, Any]] = []
        player_rec: dict[str, Any] | None = None
        for entry in sorted_entries:
            is_player = entry.car_index == player.car_index
            raw_dist = float(raw_player_dist) if is_player else entry.lap_distance_m
            if raw_dist is None:
                continue

            car_dist = float(raw_dist) % track_len
            lap_pct = round((car_dist / track_len) * 100.0, 1)
            sector = _derive_sector(
                lap_pct,
                player_sector if is_player else entry.sector,
            )
            dist_ahead_m = (car_dist - player_dist) % track_len
            dist_behind_m = (player_dist - car_dist) % track_len

            if is_player:
                signed_dist_m = 0.0
                relation = "self"
            else:
                signed_dist_m = (
                    round(dist_ahead_m, 1)
                    if dist_ahead_m <= track_len / 2.0
                    else round(-dist_behind_m, 1)
                )
                car_total_dist = max(0, int(entry.current_lap) - 1) * track_len + float(raw_dist)
                race_delta_laps = (car_total_dist - player_total_dist) / track_len
                if race_delta_laps <= -0.5:
                    relation = "lapped_car"
                elif race_delta_laps >= 0.5:
                    relation = "lapping_player"
                elif entry.position < player.position:
                    relation = "racing_ahead"
                else:
                    relation = "racing_behind"

            rec = {
                "car_index": entry.car_index,
                "position": entry.position,
                "driver_name": entry.driver_name,
                "current_lap": player_lap if is_player else entry.current_lap,
                "lap_pct": lap_pct,
                "lap_distance_m": round(car_dist, 1),
                "sector": sector,
                "signed_distance_m": signed_dist_m,
                "relation": relation,
                "in_pits": bool(own_car.in_pits) if (is_player and own_car is not None and own_car.in_pits is not None) else bool(entry.in_pits),
                "tyre_compound": entry.tyre_compound,
                "is_player": is_player,
                "_dist_ahead": dist_ahead_m,
                "_dist_behind": dist_behind_m,
            }
            records.append(rec)
            if is_player:
                player_rec = rec

        on_track_others = [r for r in records if not r["is_player"] and not r["in_pits"]]

        physical_ahead: dict[str, Any] | None = None
        if on_track_others:
            ahead_sorted = sorted(
                on_track_others,
                key=lambda r: (0 if r["_dist_ahead"] > 0.0 else 1, r["_dist_ahead"], r["position"]),
            )
            best_ahead = ahead_sorted[0]
            physical_ahead = _format_physical_neighbor(
                best_ahead, best_ahead["_dist_ahead"], ref_speed_mps
            )

        physical_behind: dict[str, Any] | None = None
        if on_track_others:
            behind_sorted = sorted(
                on_track_others,
                key=lambda r: (0 if r["_dist_behind"] > 0.0 else 1, r["_dist_behind"], r["position"]),
            )
            best_behind = behind_sorted[0]
            physical_behind = _format_physical_neighbor(
                best_behind, best_behind["_dist_behind"], ref_speed_mps
            )

        if nearby_only:
            chosen: list[dict[str, Any]] = []
            seen_cars: set[int] = set()
            if player_rec is not None:
                chosen.append(player_rec)
                seen_cars.add(int(player_rec["car_index"]))
            if on_track_others:
                for r in sorted(
                    on_track_others,
                    key=lambda r: (0 if r["_dist_ahead"] > 0.0 else 1, r["_dist_ahead"], r["position"]),
                )[:3]:
                    if r["car_index"] not in seen_cars:
                        chosen.append(r)
                        seen_cars.add(int(r["car_index"]))
                for r in sorted(
                    on_track_others,
                    key=lambda r: (0 if r["_dist_behind"] > 0.0 else 1, r["_dist_behind"], r["position"]),
                )[:3]:
                    if r["car_index"] not in seen_cars:
                        chosen.append(r)
                        seen_cars.add(int(r["car_index"]))
            chosen.sort(key=lambda r: (r["signed_distance_m"], r["position"]))
            cars_out = [_compact_car_entry(r) for r in chosen]
        else:
            all_sorted = sorted(records, key=lambda r: (r["lap_pct"], r["position"]))
            cars_out = [_compact_car_entry(r) for r in all_sorted]

        active_hazards = _build_active_hazards(flags, player_dist, track_len, ref_speed_mps)
        track_flags = {
            "flag": flags.flag.value if flags is not None else FlagType.NONE.value,
            "safety_car": flags.safety_car.value if flags is not None else SafetyCarStatus.NONE.value,
            "sector_flags": (
                [sf.value for sf in flags.sector_flags]
                if flags is not None
                else [FlagType.NONE.value] * 3
            ),
        }

        return ToolResult.ok(
            {
                "session_id": session.id,
                "track_name": sess_state.track_name if sess_state is not None else session.track,
                "track_length_m": round(track_len, 1),
                "player": {
                    "position": player.position,
                    "car_index": player.car_index,
                    "driver_name": player.driver_name,
                    "current_lap": player_lap,
                    "lap_distance_m": round(player_dist, 1),
                    "lap_pct": player_pct,
                    "sector": player_sector,
                    "in_pits": bool(player_rec["in_pits"]) if player_rec is not None else bool(player.in_pits),
                    "speed_kph": own_car.speed_kph if own_car is not None else None,
                },
                "physical_ahead": physical_ahead,
                "physical_behind": physical_behind,
                "track_flags": track_flags,
                "active_hazards": active_hazards,
                "cars": cars_out,
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )
