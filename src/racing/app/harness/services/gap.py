"""GapService: leaderboard ordering, native/derived car gaps, and relative pace."""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.capabilities import (
    enrich_capabilities,
    telemetry_health,
)
from racing.common.canonical import DomainName, DriverStanding, OwnCarState, Provenance, SessionState, StandingsState

_POS_PATTERN = re.compile(r"^p?(\d+)$", re.IGNORECASE)


def _resolve_reference_speed_mps(
    standings: StandingsState,
    own_car: OwnCarState | None,
    session_state: SessionState | None,
) -> float | None:
    track_length_m = session_state.track_length_m if session_state is not None else None
    if track_length_m is not None and track_length_m > 0.0:
        candidates: list[int] = []
        for entry in standings.entries:
            if entry.car_index == standings.player_car_index or entry.position == 1:
                if entry.last_lap_ms is not None and entry.last_lap_ms > 0:
                    candidates.append(entry.last_lap_ms)
                elif entry.best_lap_ms is not None and entry.best_lap_ms > 0:
                    candidates.append(entry.best_lap_ms)
        if not candidates:
            for entry in standings.entries:
                if entry.last_lap_ms is not None and entry.last_lap_ms > 0:
                    candidates.append(entry.last_lap_ms)
                    break
        if candidates:
            return track_length_m / (candidates[0] / 1000.0)

    if own_car is not None and own_car.speed_kph is not None and own_car.speed_kph >= 30.0:
        return own_car.speed_kph / 3.6
    return None


def _derive_gap_between(
    ahead: DriverStanding,
    behind: DriverStanding,
    sorted_entries: list[DriverStanding],
    track_length_m: float | None,
    ref_speed_mps: float | None,
) -> tuple[float | None, Provenance]:
    if ahead.car_index == behind.car_index:
        return 0.0, Provenance.NATIVE

    if behind.position == ahead.position + 1 and behind.gap_to_car_ahead_s is not None:
        return round(max(0.0, float(behind.gap_to_car_ahead_s)), 3), Provenance.NATIVE

    if ahead.position == 1 and behind.gap_to_leader_s is not None:
        return round(max(0.0, float(behind.gap_to_leader_s)), 3), Provenance.NATIVE

    if ahead.gap_to_leader_s is not None and behind.gap_to_leader_s is not None:
        return (
            round(max(0.0, float(behind.gap_to_leader_s) - float(ahead.gap_to_leader_s)), 3),
            Provenance.DERIVED,
        )

    between = [
        e for e in sorted_entries if ahead.position < e.position <= behind.position
    ]
    if between and all(e.gap_to_car_ahead_s is not None for e in between):
        total = sum(float(e.gap_to_car_ahead_s) for e in between if e.gap_to_car_ahead_s is not None)
        return round(max(0.0, total), 3), Provenance.DERIVED

    if (
        track_length_m is not None
        and track_length_m > 0.0
        and ref_speed_mps is not None
        and ref_speed_mps > 0.0
        and ahead.lap_distance_m is not None
        and behind.lap_distance_m is not None
    ):
        dist_ahead = max(0, ahead.current_lap - 1) * track_length_m + ahead.lap_distance_m
        dist_behind = max(0, behind.current_lap - 1) * track_length_m + behind.lap_distance_m
        return round(max(0.0, (dist_ahead - dist_behind) / ref_speed_mps), 3), Provenance.DERIVED

    return None, Provenance.UNAVAILABLE


def _resolve_player_entry(
    sorted_entries: list[DriverStanding],
    standings: StandingsState,
    own_car: OwnCarState | None,
) -> DriverStanding | None:
    if standings.player_car_index is not None:
        for entry in sorted_entries:
            if entry.car_index == standings.player_car_index:
                return entry
    if own_car is not None and own_car.position is not None:
        for entry in sorted_entries:
            if entry.position == own_car.position:
                return entry
    return sorted_entries[0] if sorted_entries else None


class GapService:
    """Computes leaderboard slices and relative gaps/pace between player and target cars."""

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

    def get_leaderboard(
        self,
        *,
        top_n: int = 10,
        around_player: int = 2,
    ) -> ToolResult:
        """Return ordered standings for the top N cars plus a window around the player."""
        if top_n <= 0 or around_player < 0:
            raise ValueError("top_n must be positive and around_player must be non-negative")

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
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        sess_snap = self._repo.current(DomainName.SESSION, session.id)
        own_car = own_snap.state if own_snap is not None else None
        sess_state = sess_snap.state if sess_snap is not None else None
        track_length_m = sess_state.track_length_m if sess_state is not None else None
        ref_speed_mps = _resolve_reference_speed_mps(standings, own_car, sess_state)

        sorted_entries = sorted(standings.entries, key=lambda e: (e.position, e.car_index))
        player = _resolve_player_entry(sorted_entries, standings, own_car)
        leader = sorted_entries[0]

        selected: list[DriverStanding] = []
        for idx, entry in enumerate(sorted_entries):
            in_top = entry.position <= top_n
            in_window = (
                player is not None
                and abs(entry.position - player.position) <= around_player
            )
            if in_top or in_window:
                selected.append(entry)

        formatted: list[dict[str, Any]] = []
        pos_lookup = {e.position: e for e in sorted_entries}
        for entry in selected:
            if entry.position == 1:
                gap_leader, gap_leader_prov = 0.0, Provenance.NATIVE
            elif entry.gap_to_leader_s is not None:
                gap_leader, gap_leader_prov = (
                    round(float(entry.gap_to_leader_s), 3),
                    Provenance.NATIVE,
                )
            else:
                gap_leader, gap_leader_prov = _derive_gap_between(
                    leader, entry, sorted_entries, track_length_m, ref_speed_mps
                )

            ahead_car = pos_lookup.get(entry.position - 1)
            if entry.position == 1 or ahead_car is None:
                gap_ahead, gap_ahead_prov = 0.0, Provenance.NATIVE
            elif entry.gap_to_car_ahead_s is not None:
                gap_ahead, gap_ahead_prov = (
                    round(float(entry.gap_to_car_ahead_s), 3),
                    Provenance.NATIVE,
                )
            else:
                gap_ahead, gap_ahead_prov = _derive_gap_between(
                    ahead_car, entry, sorted_entries, track_length_m, ref_speed_mps
                )

            formatted.append(
                {
                    "position": entry.position,
                    "car_index": entry.car_index,
                    "driver_name": entry.driver_name,
                    "current_lap": entry.current_lap,
                    "gap_to_leader_s": gap_leader,
                    "gap_to_leader_provenance": gap_leader_prov.value,
                    "gap_to_car_ahead_s": gap_ahead,
                    "gap_to_car_ahead_provenance": gap_ahead_prov.value,
                    "last_lap_ms": entry.last_lap_ms,
                    "best_lap_ms": entry.best_lap_ms,
                    "tyre_compound": entry.tyre_compound,
                    "in_pits": entry.in_pits,
                    "pit_stops": entry.pit_stops,
                    "is_player": player is not None and entry.car_index == player.car_index,
                }
            )

        return ToolResult.ok(
            {
                "session_id": session.id,
                "total_cars": len(sorted_entries),
                "player_position": player.position if player is not None else None,
                "entries": formatted,
                "units": {"gap": "s", "lap_time": "ms"},
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )

    def get_gap_to(
        self,
        *,
        target: str = "ahead",
        car_index: int | None = None,
    ) -> ToolResult:
        """Return gap and recent lap-pace comparison to a specific car or relative slot."""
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
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        sess_snap = self._repo.current(DomainName.SESSION, session.id)
        own_car = own_snap.state if own_snap is not None else None
        sess_state = sess_snap.state if sess_snap is not None else None
        track_length_m = sess_state.track_length_m if sess_state is not None else None
        ref_speed_mps = _resolve_reference_speed_mps(standings, own_car, sess_state)

        sorted_entries = sorted(standings.entries, key=lambda e: (e.position, e.car_index))
        player = _resolve_player_entry(sorted_entries, standings, own_car)
        if player is None:
            return ToolResult.unavailable(
                "Player car could not be identified in standings",
                data_age=health["data_age_s"],
            )

        target_norm = target.strip().lower()
        target_entry: DriverStanding | None = None
        if car_index is not None:
            for entry in sorted_entries:
                if entry.car_index == car_index:
                    target_entry = entry
                    break
        elif target_norm in ("ahead", "car_ahead", "front"):
            if player.position <= 1:
                return ToolResult.ok(
                    {
                        "session_id": session.id,
                        "player_position": player.position,
                        "is_leader": True,
                        "direction": "ahead",
                        "gap_s": 0.0,
                        "gap_provenance": Provenance.NATIVE.value,
                        "message": "Player is currently leading the race (P1); no car ahead.",
                        "units": {"gap": "s", "pace_delta": "s"},
                        "telemetry": health,
                    },
                    data_age=health["data_age_s"],
                )
            for entry in sorted_entries:
                if entry.position == player.position - 1:
                    target_entry = entry
                    break
        elif target_norm in ("behind", "car_behind", "rear"):
            for entry in sorted_entries:
                if entry.position == player.position + 1:
                    target_entry = entry
                    break
            if target_entry is None:
                return ToolResult.ok(
                    {
                        "session_id": session.id,
                        "player_position": player.position,
                        "is_last": True,
                        "direction": "behind",
                        "gap_s": None,
                        "gap_provenance": Provenance.UNAVAILABLE.value,
                        "message": "No car behind player in current standings.",
                        "units": {"gap": "s", "pace_delta": "s"},
                        "telemetry": health,
                    },
                    data_age=health["data_age_s"],
                )
        elif target_norm == "leader":
            target_entry = sorted_entries[0]
        else:
            pos_match = _POS_PATTERN.match(target_norm)
            if pos_match:
                wanted_pos = int(pos_match.group(1))
                for entry in sorted_entries:
                    if entry.position == wanted_pos:
                        target_entry = entry
                        break
            else:
                for entry in sorted_entries:
                    if entry.driver_name and target_norm in entry.driver_name.lower():
                        target_entry = entry
                        break

        if target_entry is None:
            return ToolResult.unavailable(
                f"Could not find target car matching '{target}'",
                data_age=health["data_age_s"],
            )

        if target_entry.car_index == player.car_index:
            direction = "self"
            gap_s: float | None = 0.0
            gap_prov = Provenance.NATIVE
        elif target_entry.position < player.position:
            direction = "ahead"
            gap_s, gap_prov = _derive_gap_between(
                target_entry, player, sorted_entries, track_length_m, ref_speed_mps
            )
        else:
            direction = "behind"
            gap_s, gap_prov = _derive_gap_between(
                player, target_entry, sorted_entries, track_length_m, ref_speed_mps
            )

        pace_delta_s: float | None = None
        pace_trend: str | None = None
        if (
            player.last_lap_ms is not None
            and player.last_lap_ms > 0
            and target_entry.last_lap_ms is not None
            and target_entry.last_lap_ms > 0
        ):
            pace_delta_s = round((player.last_lap_ms - target_entry.last_lap_ms) / 1000.0, 3)
            if abs(pace_delta_s) < 0.05:
                pace_trend = "even"
            elif pace_delta_s < 0:
                pace_trend = "faster"
            else:
                pace_trend = "slower"

        return ToolResult.ok(
            {
                "session_id": session.id,
                "direction": direction,
                "player": {
                    "position": player.position,
                    "car_index": player.car_index,
                    "driver_name": player.driver_name,
                    "current_lap": player.current_lap,
                    "last_lap_ms": player.last_lap_ms,
                    "tyre_compound": player.tyre_compound,
                },
                "target": {
                    "position": target_entry.position,
                    "car_index": target_entry.car_index,
                    "driver_name": target_entry.driver_name,
                    "current_lap": target_entry.current_lap,
                    "last_lap_ms": target_entry.last_lap_ms,
                    "tyre_compound": target_entry.tyre_compound,
                    "in_pits": target_entry.in_pits,
                },
                "gap_s": gap_s,
                "gap_provenance": gap_prov.value,
                "laps_delta": target_entry.current_lap - player.current_lap,
                "pace_delta_last_lap_s": pace_delta_s,
                "pace_trend": pace_trend,
                "units": {"gap": "s", "pace_delta": "s"},
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )
