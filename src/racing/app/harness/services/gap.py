"""GapService: leaderboard ordering, native/derived car gaps, and relative pace."""

from __future__ import annotations

import functools
import re
from dataclasses import asdict, dataclass
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.base import TelemetryService
from racing.common.canonical import DomainName, DriverStanding, OwnCarState, Provenance, SessionState, StandingsState
from racing.common.units import kph_to_mps, ms_to_s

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
            return track_length_m / ms_to_s(candidates[0])

    if own_car is not None and own_car.speed_kph is not None and own_car.speed_kph >= 30.0:
        return kph_to_mps(own_car.speed_kph)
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


@dataclass(frozen=True)
class LeaderboardEntry:
    """One car on the leaderboard, with native or derived gaps."""

    position: int
    car_index: int
    driver_name: str | None
    current_lap: int
    gap_to_leader_s: float | None
    gap_to_leader_provenance: str
    gap_to_car_ahead_s: float | None
    gap_to_car_ahead_provenance: str
    last_lap_ms: int | None
    best_lap_ms: int | None
    tyre_compound: str | None
    in_pits: bool | None
    pit_stops: int | None
    is_player: bool


@dataclass(frozen=True)
class Leaderboard:
    session_id: int
    total_cars: int
    player_position: int | None
    entries: tuple[LeaderboardEntry, ...]
    telemetry: dict[str, Any]

    def to_tool_result(self) -> ToolResult:
        return ToolResult.ok(
            {
                "session_id": self.session_id,
                "total_cars": self.total_cars,
                "player_position": self.player_position,
                "entries": [asdict(e) for e in self.entries],
                "units": {"gap": "s", "lap_time": "ms"},
                "telemetry": self.telemetry,
            },
            data_age=self.telemetry["data_age_s"],
        )


_GAP_UNITS = {"gap": "s", "pace_delta": "s"}


@dataclass(frozen=True)
class GapReading:
    """The gap from the player to one car, or that there is no car there (the player leads or is last)."""

    session_id: int
    player: DriverStanding
    target: DriverStanding | None  # None: no car in that direction
    direction: str
    gap_s: float | None
    gap_provenance: Provenance
    telemetry: dict[str, Any]

    @property
    def target_view(self) -> dict[str, Any] | None:
        """The target car as the tools show it, or None when there is no car there."""
        return {**_car_view(self.target), "in_pits": self.target.in_pits} if self.target is not None else None

    def to_tool_result(self) -> ToolResult:
        data = self._no_car_data() if self.target is None else self._car_data(self.target)
        return ToolResult.ok(
            {"session_id": self.session_id, **data, "units": dict(_GAP_UNITS), "telemetry": self.telemetry},
            data_age=self.telemetry["data_age_s"],
        )

    def _car_data(self, target: DriverStanding) -> dict[str, Any]:
        pace_delta_s, pace_trend = _pace(self.player, target)
        return {
            "direction": self.direction,
            "player": _car_view(self.player),
            "target": self.target_view,
            "gap_s": self.gap_s,
            "gap_provenance": self.gap_provenance.value,
            "laps_delta": target.current_lap - self.player.current_lap,
            "pace_delta_last_lap_s": pace_delta_s,
            "pace_trend": pace_trend,
        }

    def _no_car_data(self) -> dict[str, Any]:
        leading = self.direction == "ahead"
        return {
            "player_position": self.player.position,
            "is_leader" if leading else "is_last": True,
            "direction": self.direction,
            "gap_s": self.gap_s,
            "gap_provenance": self.gap_provenance.value,
            "message": (
                "Player is currently leading the race (P1); no car ahead."
                if leading
                else "No car behind player in current standings."
            ),
        }


@dataclass(frozen=True)
class _StandingsView:
    """The standings ordered by position, the player's entry and what gap derivation needs."""

    session_id: int
    health: dict[str, Any]
    entries: list[DriverStanding]
    player: DriverStanding | None
    track_length_m: float | None
    ref_speed_mps: float | None

    def gap_between(self, ahead: DriverStanding, behind: DriverStanding) -> tuple[float | None, Provenance]:
        return _derive_gap_between(ahead, behind, self.entries, self.track_length_m, self.ref_speed_mps)

    def gap_to_leader(self, entry: DriverStanding) -> tuple[float | None, Provenance]:
        if entry.position == 1:
            return 0.0, Provenance.NATIVE
        if entry.gap_to_leader_s is not None:
            return round(float(entry.gap_to_leader_s), 3), Provenance.NATIVE
        return self.gap_between(self.entries[0], entry)

    def gap_to_car_ahead(self, entry: DriverStanding, ahead: DriverStanding | None) -> tuple[float | None, Provenance]:
        if entry.position == 1 or ahead is None:
            return 0.0, Provenance.NATIVE
        if entry.gap_to_car_ahead_s is not None:
            return round(float(entry.gap_to_car_ahead_s), 3), Provenance.NATIVE
        return self.gap_between(ahead, entry)

    def leaderboard_entry(self, entry: DriverStanding, ahead: DriverStanding | None) -> LeaderboardEntry:
        gap_leader, gap_leader_prov = self.gap_to_leader(entry)
        gap_ahead, gap_ahead_prov = self.gap_to_car_ahead(entry, ahead)
        return LeaderboardEntry(
            position=entry.position,
            car_index=entry.car_index,
            driver_name=entry.driver_name,
            current_lap=entry.current_lap,
            gap_to_leader_s=gap_leader,
            gap_to_leader_provenance=gap_leader_prov.value,
            gap_to_car_ahead_s=gap_ahead,
            gap_to_car_ahead_provenance=gap_ahead_prov.value,
            last_lap_ms=entry.last_lap_ms,
            best_lap_ms=entry.best_lap_ms,
            tyre_compound=entry.tyre_compound,
            in_pits=entry.in_pits,
            pit_stops=entry.pit_stops,
            is_player=self.player is not None and entry.car_index == self.player.car_index,
        )


class GapService(TelemetryService):
    """Computes leaderboard slices and relative gaps/pace between player and target cars."""

    def _standings(self) -> _StandingsView | ToolResult:
        read = self._read(
            DomainName.STANDINGS,
            capability="standings.entries",
            unsupported="Game does not expose standings telemetry",
            missing="No standings telemetry received yet",
            ready=lambda s: bool(s.entries),
        )
        if isinstance(read, ToolResult):
            return read
        standings: StandingsState = read.state
        own_snap = self._repo.current(DomainName.OWN_CAR, read.session.id)
        sess_snap = self._repo.current(DomainName.SESSION, read.session.id)
        own_car = own_snap.state if own_snap is not None else None
        sess_state = sess_snap.state if sess_snap is not None else None
        entries = sorted(standings.entries, key=lambda e: (e.position, e.car_index))
        return _StandingsView(
            session_id=read.session.id,
            health=read.health,
            entries=entries,
            player=_resolve_player_entry(entries, standings, own_car),
            track_length_m=sess_state.track_length_m if sess_state is not None else None,
            ref_speed_mps=_resolve_reference_speed_mps(standings, own_car, sess_state),
        )

    def leaderboard(self, *, top_n: int = 10, around_player: int = 2) -> Leaderboard | ToolResult:
        """The top N cars plus a window around the player, or why the standings are unavailable."""
        if top_n <= 0 or around_player < 0:
            raise ValueError("top_n must be positive and around_player must be non-negative")
        view = self._standings()
        if isinstance(view, ToolResult):
            return view
        player = view.player
        by_position = {e.position: e for e in view.entries}
        selected = [
            e for e in view.entries
            if e.position <= top_n or (player is not None and abs(e.position - player.position) <= around_player)
        ]
        return Leaderboard(
            session_id=view.session_id,
            total_cars=len(view.entries),
            player_position=player.position if player is not None else None,
            entries=tuple(view.leaderboard_entry(e, by_position.get(e.position - 1)) for e in selected),
            telemetry=view.health,
        )

    def get_leaderboard(self, *, top_n: int = 10, around_player: int = 2) -> ToolResult:
        """Return ordered standings for the top N cars plus a window around the player."""
        board = self.leaderboard(top_n=top_n, around_player=around_player)
        return board if isinstance(board, ToolResult) else board.to_tool_result()

    def gap_to(self, *, target: str = "ahead", car_index: int | None = None) -> GapReading | ToolResult:
        """The gap to a specific car or relative slot, or why it cannot be measured."""
        view = self._standings()
        if isinstance(view, ToolResult):
            return view
        player = view.player
        if player is None:
            return ToolResult.unavailable(
                "Player car could not be identified in standings", data_age=view.health["data_age_s"]
            )
        found = _find_target(view.entries, player, target, car_index)
        if found is None:
            return ToolResult.unavailable(
                f"Could not find target car matching '{target}'", data_age=view.health["data_age_s"]
            )
        reading = functools.partial(GapReading, view.session_id, player, telemetry=view.health)
        if found == "leader":
            return reading(None, "ahead", 0.0, Provenance.NATIVE)
        if found == "last":
            return reading(None, "behind", None, Provenance.UNAVAILABLE)
        assert isinstance(found, DriverStanding)
        if found.car_index == player.car_index:
            return reading(found, "self", 0.0, Provenance.NATIVE)
        if found.position < player.position:
            return reading(found, "ahead", *view.gap_between(found, player))
        return reading(found, "behind", *view.gap_between(player, found))

    def get_gap_to(self, *, target: str = "ahead", car_index: int | None = None) -> ToolResult:
        """Return gap and recent lap-pace comparison to a specific car or relative slot."""
        reading = self.gap_to(target=target, car_index=car_index)
        return reading if isinstance(reading, ToolResult) else reading.to_tool_result()


_AHEAD = ("ahead", "car_ahead", "front")
_BEHIND = ("behind", "car_behind", "rear")


def _first(entries: list[DriverStanding], pred: Any) -> DriverStanding | None:
    return next((e for e in entries if pred(e)), None)


def _find_target(
    entries: list[DriverStanding], player: DriverStanding, target: str, car_index: int | None
) -> DriverStanding | str | None:
    """The car ``target`` names: a car index, ahead/behind/leader, a position ("P3") or part of a name.

    Returns ``"leader"`` / ``"last"`` when the player has no car ahead / behind.
    """
    target_norm = target.strip().lower()
    if car_index is not None:
        return _first(entries, lambda e: e.car_index == car_index)
    if target_norm in _AHEAD:
        if player.position <= 1:
            return "leader"
        return _first(entries, lambda e: e.position == player.position - 1)
    if target_norm in _BEHIND:
        return _first(entries, lambda e: e.position == player.position + 1) or "last"
    if target_norm == "leader":
        return entries[0]
    pos_match = _POS_PATTERN.match(target_norm)
    if pos_match:
        wanted_pos = int(pos_match.group(1))
        return _first(entries, lambda e: e.position == wanted_pos)
    return _first(entries, lambda e: bool(e.driver_name) and target_norm in e.driver_name.lower())


def _pace(player: DriverStanding, target: DriverStanding) -> tuple[float | None, str | None]:
    """Last-lap pace difference (negative: the player was faster) and its trend."""
    if not (player.last_lap_ms and player.last_lap_ms > 0 and target.last_lap_ms and target.last_lap_ms > 0):
        return None, None
    delta = round(ms_to_s(player.last_lap_ms - target.last_lap_ms), 3)
    if abs(delta) < 0.05:
        return delta, "even"
    return delta, "faster" if delta < 0 else "slower"


def _car_view(entry: DriverStanding) -> dict[str, Any]:
    return {
        "position": entry.position,
        "car_index": entry.car_index,
        "driver_name": entry.driver_name,
        "current_lap": entry.current_lap,
        "last_lap_ms": entry.last_lap_ms,
        "tyre_compound": entry.tyre_compound,
    }
