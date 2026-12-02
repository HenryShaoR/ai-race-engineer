"""PitRejoinService: roughly where the player would rejoin after a pit stop.

A stop costs a fixed per-game drive-through time (the pit lane against the track) plus the time
stood in the box: the caller's figure (e.g. longer to refuel) or the game's fixed stop time.
Penalties still to serve are added: unserved time penalties (served at the stop), a further
drive-through per pending drive-through, and a drive-through plus its standing time per
pending stop-and-go. It is an estimate; the figures are rough on purpose.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from racing.app.harness.records import EventRecord, ToolResult
from racing.app.harness.services.base import TelemetryService
from racing.app.harness.services.gap import GapService, LeaderboardEntry
from racing.common.canonical import DomainName
from racing.common.events.catalog import EventType
from racing.common.events.penalties import PenaltyCategory, PenaltyKind
from racing.common.games import rules_for
from racing.common.units import ms_to_s

STOP_GO_DEFAULT_S = 10.0


@dataclass(frozen=True)
class Penalties:
    time_penalty_s: float = 0.0
    drive_throughs: int = 0
    stop_go_s: tuple[float, ...] = ()
    unknown_pending: int = 0  # rF2/LMU report a pending penalty without its kind


def pending_penalties(events: list[EventRecord]) -> Penalties:
    """What the player still has to serve, from the session's events.

    Time penalties count from the player's last pit exit (they are served at a stop).
    """
    last_exit = max((e.created_at for e in events if e.type == EventType.PIT_EXIT), default=None)
    issued = [e for e in events if e.type == EventType.PENALTY_ISSUED and e.payload.get("is_player", True) is not False
              and e.payload.get("category") == PenaltyCategory.PENALTY]
    served = [str(e.payload.get("penalty")) for e in events if e.type == EventType.PENALTY_SERVED]
    kinds = [str(e.payload.get("penalty")) for e in issued]
    stop_gos = [float(e.payload.get("stop_go_seconds") or STOP_GO_DEFAULT_S)
                for e in issued if e.payload.get("penalty") == PenaltyKind.STOP_GO]
    time_s = sum(float(e.payload.get("penalty_seconds") or 0.0) for e in issued
                 if e.payload.get("penalty") == PenaltyKind.TIME_PENALTY and (last_exit is None or e.created_at > last_exit))
    return Penalties(
        time_penalty_s=time_s,
        drive_throughs=max(0, kinds.count(PenaltyKind.DRIVE_THROUGH) - served.count(PenaltyKind.DRIVE_THROUGH)),
        stop_go_s=tuple(stop_gos[served.count(PenaltyKind.STOP_GO):]),
        unknown_pending=max(0, kinds.count(PenaltyKind.PENDING_PENALTY) - served.count(PenaltyKind.SERVED_WHILE_STOPPED)),
    )


def _rejoin_neighbour(entry: LeaderboardEntry, gap_s: float) -> dict[str, Any]:
    return {"driver_name": entry.driver_name, "position_now": entry.position, "car_index": entry.car_index,
            "gap_s": round(gap_s, 1), "in_pits_now": bool(entry.in_pits)}


def project(entries: Sequence[LeaderboardEntry], total_loss_s: float) -> dict[str, Any] | None:
    """Where the player falls among the others once ``total_loss_s`` is added to their gap to the leader."""
    player = next((e for e in entries if e.is_player), None)
    if player is None or player.gap_to_leader_s is None:
        return None
    projected = float(player.gap_to_leader_s) + total_loss_s
    others = sorted(
        (e for e in entries if not e.is_player and e.gap_to_leader_s is not None),
        key=lambda e: float(e.gap_to_leader_s or 0.0),
    )
    ahead = [e for e in others if float(e.gap_to_leader_s or 0.0) <= projected]
    behind = [e for e in others if float(e.gap_to_leader_s or 0.0) > projected]
    return {
        "current_position": player.position,
        "estimated_position": len(ahead) + 1,
        "car_ahead": _rejoin_neighbour(ahead[-1], projected - float(ahead[-1].gap_to_leader_s or 0.0)) if ahead else None,
        "car_behind": _rejoin_neighbour(behind[0], float(behind[0].gap_to_leader_s or 0.0) - projected) if behind else None,
    }


class PitRejoinService(TelemetryService):
    def __init__(self, repo: Any, *, gap_service: GapService, **kwargs: Any) -> None:
        super().__init__(repo, **kwargs)
        self._gaps = gap_service

    def _rejoin_distance(self, session_id: int, total_s: float) -> float | None:
        """Where on the lap the player would be ``total_s`` later than now, at their lap's average speed."""
        sess = self._repo.current(DomainName.SESSION, session_id)
        own = self._repo.current(DomainName.OWN_CAR, session_id)
        length = sess.state.track_length_m if sess is not None and sess.state is not None else None
        car = own.state if own is not None else None
        lap_ms = (car.last_lap_time_ms or car.best_lap_time_ms) if car is not None else None
        if not length or not lap_ms or car is None or car.lap_distance_m is None:
            return None
        return round((car.lap_distance_m - total_s * length / ms_to_s(lap_ms)) % length, 1)

    def estimate(self, *, stationary_s: float | None = None) -> ToolResult:
        board = self._gaps.leaderboard(top_n=1000, around_player=0)
        if isinstance(board, ToolResult):
            return board
        session = self._repo.active_session()
        assert session is not None  # the leaderboard read checked it
        rules = rules_for(session.game_id)
        box_s = float(stationary_s) if stationary_s is not None else rules.pit_stop_s
        pens = pending_penalties(self._repo.events_since(0, session_id=session.id, limit=5000))
        dt_s = rules.drive_through_s
        penalty_s = pens.time_penalty_s + pens.drive_throughs * dt_s + sum(sg + dt_s for sg in pens.stop_go_s)
        total = dt_s + box_s + penalty_s
        placed = project(board.entries, total)
        if placed is None:
            return ToolResult.unavailable(
                "The player's gap to the leader is not known yet", data_age=board.telemetry["data_age_s"]
            )
        notes = ["Rough estimate: fixed pit-lane and stop times for this game."]
        if pens.unknown_pending:
            notes.append("A penalty of unknown kind is pending; it is not included.")
        if pens.drive_throughs or pens.stop_go_s:
            notes.append("Drive-throughs and stop-and-gos are served on separate visits; both are included.")
        return ToolResult.ok({
            **placed,
            "total_time_lost_s": round(total, 1),
            "breakdown": {
                "drive_through_s": dt_s,
                "stationary_s": round(box_s, 1),
                "stationary_source": "given" if stationary_s is not None else "typical stop for this game",
                "time_penalties_s": pens.time_penalty_s,
                "drive_throughs_pending": pens.drive_throughs,
                "stop_go_pending_s": list(pens.stop_go_s),
                "penalties_s": round(penalty_s, 1),
            },
            "rejoin_lap_distance_m": self._rejoin_distance(session.id, total),
            "notes": notes,
        }, data_age=board.telemetry["data_age_s"])
