"""TrackMapService: 1D circular circuit map with physical traffic and hazard marshal zones."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.base import TelemetryService
from racing.app.harness.services.gap import (
    _resolve_player_entry,
    _resolve_reference_speed_mps,
)
from racing.common.canonical import (
    DomainName,
    DriverStanding,
    FlagsState,
    FlagType,
    OwnCarState,
    SafetyCarStatus,
    StandingsState,
)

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


def _hazard(
    *,
    zone_index: int | None,
    flag: FlagType,
    sector: int,
    start_frac: float,
    end_frac: float,
    player_dist: float,
    track_length_m: float,
    ref_speed_mps: float | None,
) -> dict[str, Any]:
    start_m = round(start_frac * track_length_m, 1)
    end_m = round(end_frac * track_length_m, 1)
    in_zone = start_m <= player_dist < end_m
    dist_ahead_m = 0.0 if in_zone else round((start_m - player_dist) % track_length_m, 1)
    return {
        "zone_index": zone_index,
        "flag": flag.value,
        "sector": sector,
        "start_pct": round(start_frac * 100.0, 1),
        "end_pct": round(end_frac * 100.0, 1),
        "start_m": start_m,
        "end_m": end_m,
        "in_zone": in_zone,
        "distance_ahead_m": dist_ahead_m,
        "estimated_time_ahead_s": round(dist_ahead_m / ref_speed_mps, 2) if ref_speed_mps else None,
    }


def _build_active_hazards(
    flags: FlagsState | None,
    player_dist: float,
    track_length_m: float,
    ref_speed_mps: float | None,
) -> list[dict[str, Any]]:
    """Flagged marshal zones (F1), else flagged sectors, ordered by distance ahead of the player."""
    if flags is None:
        return []
    where: dict[str, Any] = dict(player_dist=player_dist, track_length_m=track_length_m, ref_speed_mps=ref_speed_mps)
    hazards: list[dict[str, Any]] = []
    if flags.marshal_zones:
        zones = flags.marshal_zones
        for idx, zone in enumerate(zones):
            if zone.flag not in _HAZARD_FLAGS:
                continue
            start_frac = max(0.0, min(1.0, float(zone.start_frac)))
            end_frac = max(start_frac, min(1.0, float(zones[idx + 1].start_frac))) if idx + 1 < len(zones) else 1.0
            hazards.append(_hazard(zone_index=idx + 1, flag=zone.flag, sector=min(3, max(1, int(start_frac * 3.0) + 1)),
                                   start_frac=start_frac, end_frac=end_frac, **where))
    else:
        for sec_idx, sf in enumerate(flags.sector_flags, start=1):
            if sf in _HAZARD_FLAGS:
                hazards.append(_hazard(zone_index=None, flag=sf, sector=sec_idx, start_frac=(sec_idx - 1) / 3.0,
                                       end_frac=sec_idx / 3.0, **where))
    hazards.sort(key=lambda h: (h["distance_ahead_m"], h["start_pct"]))
    return hazards


def _ahead_key(rec: dict[str, Any]) -> tuple[int, float, int]:
    return (0 if rec["_dist_ahead"] > 0.0 else 1, rec["_dist_ahead"], rec["position"])


def _behind_key(rec: dict[str, Any]) -> tuple[int, float, int]:
    return (0 if rec["_dist_behind"] > 0.0 else 1, rec["_dist_behind"], rec["position"])


def _relation(entry: DriverStanding, player: DriverStanding, car_total_dist: float, player_total_dist: float,
              track_len: float) -> str:
    race_delta_laps = (car_total_dist - player_total_dist) / track_len
    if race_delta_laps <= -0.5:
        return "lapped_car"
    if race_delta_laps >= 0.5:
        return "lapping_player"
    return "racing_ahead" if entry.position < player.position else "racing_behind"


@dataclass(frozen=True)
class _PlayerSpot:
    """Where the player is: own-car telemetry first, else the player's standings entry."""

    raw_dist: float
    dist: float  # within the lap
    lap: int
    total_dist: float
    pct: float
    sector: int


def _track_flags(flags: FlagsState | None) -> dict[str, Any]:
    if flags is None:
        return {"flag": FlagType.NONE.value, "safety_car": SafetyCarStatus.NONE.value,
                "sector_flags": [FlagType.NONE.value] * 3}
    out: dict[str, Any] = {"flag": flags.flag.value, "safety_car": flags.safety_car.value,
                           "sector_flags": [sf.value for sf in flags.sector_flags]}
    if flags.safety_car_ending:
        out["safety_car_in_this_lap"] = True
    return out


def _nearby(player_rec: dict[str, Any] | None, others: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The player and the three closest cars on each side, ordered from behind to ahead."""
    chosen = [player_rec] if player_rec is not None else []
    seen = {int(r["car_index"]) for r in chosen}
    for key in (_ahead_key, _behind_key):
        for r in sorted(others, key=key)[:3]:
            if r["car_index"] not in seen:
                chosen.append(r)
                seen.add(int(r["car_index"]))
    chosen.sort(key=lambda r: (r["signed_distance_m"], r["position"]))
    return chosen


class TrackMapService(TelemetryService):
    """Computes a 1D circular circuit map of traffic, physical neighbors, and flag zones."""

    def get_track_map(self, *, nearby_only: bool = False) -> ToolResult:
        """Return 1D circular positions, physical ahead/behind cars, and active hazard zones."""
        if not isinstance(nearby_only, bool):
            raise ValueError("nearby_only must be a boolean")
        read = self._read(
            DomainName.STANDINGS,
            capability="standings.entries",
            unsupported="Game does not expose standings telemetry",
            missing="No standings telemetry received yet",
            ready=lambda s: bool(s.entries),
        )
        if isinstance(read, ToolResult):
            return read
        session, health = read.session, read.health
        standings: StandingsState = read.state
        sess_state = self._state(DomainName.SESSION, session.id)
        own_car = self._state(DomainName.OWN_CAR, session.id)
        flags = self._state(DomainName.FLAGS, session.id)

        track_length_m = sess_state.track_length_m if sess_state is not None else None
        if track_length_m is None or track_length_m <= 0.0:
            return ToolResult.unavailable("Track length telemetry unavailable for track map",
                                          data_age=health["data_age_s"])
        sorted_entries = sorted(standings.entries, key=lambda e: (e.position, e.car_index))
        player = _resolve_player_entry(sorted_entries, standings, own_car)
        if player is None:
            return ToolResult.unavailable("Player car could not be identified in standings",
                                          data_age=health["data_age_s"])
        track_len = float(track_length_m)
        spot = self._player_spot(player, own_car, track_len)
        if spot is None:
            return ToolResult.unavailable("Player track distance unavailable", data_age=health["data_age_s"])
        ref_speed_mps = _resolve_reference_speed_mps(standings, own_car, sess_state)

        records = [
            rec for entry in sorted_entries
            if (rec := self._car_record(entry, player, own_car, spot, track_len)) is not None
        ]
        player_rec = next((r for r in records if r["is_player"]), None)
        others = [r for r in records if not r["is_player"] and not r["in_pits"]]
        physical_ahead = physical_behind = None
        if others:
            best_ahead, best_behind = min(others, key=_ahead_key), min(others, key=_behind_key)
            physical_ahead = _format_physical_neighbor(best_ahead, best_ahead["_dist_ahead"], ref_speed_mps)
            physical_behind = _format_physical_neighbor(best_behind, best_behind["_dist_behind"], ref_speed_mps)
        shown = _nearby(player_rec, others) if nearby_only else sorted(
            records, key=lambda r: (r["lap_pct"], r["position"])
        )

        return ToolResult.ok(
            {
                "session_id": session.id,
                "track_name": sess_state.track_name if sess_state is not None else session.track,
                "track_length_m": round(track_len, 1),
                "player": {
                    "position": player.position,
                    "car_index": player.car_index,
                    "driver_name": player.driver_name,
                    "current_lap": spot.lap,
                    "lap_distance_m": round(spot.dist, 1),
                    "lap_pct": spot.pct,
                    "sector": spot.sector,
                    "in_pits": bool(player_rec["in_pits"]) if player_rec is not None else bool(player.in_pits),
                    "speed_kph": own_car.speed_kph if own_car is not None else None,
                },
                "physical_ahead": physical_ahead,
                "physical_behind": physical_behind,
                "track_flags": _track_flags(flags),
                "active_hazards": _build_active_hazards(flags, spot.dist, track_len, ref_speed_mps),
                "cars": [_compact_car_entry(r) for r in shown],
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )

    def _state(self, domain: DomainName, session_id: int) -> Any:
        snap = self._repo.current(domain, session_id)
        return snap.state if snap is not None else None

    @staticmethod
    def _player_spot(player: DriverStanding, own_car: OwnCarState | None, track_len: float) -> _PlayerSpot | None:
        raw = own_car.lap_distance_m if own_car is not None and own_car.lap_distance_m is not None else None
        raw = raw if raw is not None else player.lap_distance_m
        if raw is None:
            return None
        lap = int(own_car.current_lap) if own_car is not None and own_car.current_lap is not None else int(
            player.current_lap
        )
        dist = float(raw) % track_len
        pct = round((dist / track_len) * 100.0, 1)
        reported = own_car.sector if own_car is not None and own_car.sector is not None else player.sector
        return _PlayerSpot(raw_dist=float(raw), dist=dist, lap=lap, total_dist=max(0, lap - 1) * track_len + float(raw),
                           pct=pct, sector=_derive_sector(pct, reported))

    @staticmethod
    def _car_record(
        entry: DriverStanding,
        player: DriverStanding,
        own_car: OwnCarState | None,
        spot: _PlayerSpot,
        track_len: float,
    ) -> dict[str, Any] | None:
        """One car's place on the circle relative to the player; None without a track distance."""
        is_player = entry.car_index == player.car_index
        raw_dist = spot.raw_dist if is_player else entry.lap_distance_m
        if raw_dist is None:
            return None
        car_dist = float(raw_dist) % track_len
        lap_pct = round((car_dist / track_len) * 100.0, 1)
        dist_ahead_m = (car_dist - spot.dist) % track_len
        dist_behind_m = (spot.dist - car_dist) % track_len
        if is_player:
            signed_dist_m, relation = 0.0, "self"
            in_pits = bool(own_car.in_pits) if own_car is not None and own_car.in_pits is not None else bool(
                entry.in_pits
            )
        else:
            signed_dist_m = round(dist_ahead_m, 1) if dist_ahead_m <= track_len / 2.0 else round(-dist_behind_m, 1)
            car_total_dist = max(0, int(entry.current_lap) - 1) * track_len + float(raw_dist)
            relation = _relation(entry, player, car_total_dist, spot.total_dist, track_len)
            in_pits = bool(entry.in_pits)
        return {
            "car_index": entry.car_index,
            "position": entry.position,
            "driver_name": entry.driver_name,
            "current_lap": spot.lap if is_player else entry.current_lap,
            "lap_pct": lap_pct,
            "lap_distance_m": round(car_dist, 1),
            "sector": spot.sector if is_player else _derive_sector(lap_pct, entry.sector),
            "signed_distance_m": signed_dist_m,
            "relation": relation,
            "in_pits": in_pits,
            "tyre_compound": entry.tyre_compound,
            "is_player": is_player,
            "_dist_ahead": dist_ahead_m,
            "_dist_behind": dist_behind_m,
        }
