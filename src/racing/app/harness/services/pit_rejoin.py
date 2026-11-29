"""PitRejoinService: where the player would rejoin after a pit stop, and what the stop costs.

A stop costs the pit-lane loss (driving the pit lane instead of the track over the same stretch)
plus the time stood in the box, plus whatever penalties are still to serve:

- unserved time penalties are served at the stop (added to the time in the box);
- each pending drive-through is another pass through the pit lane;
- each pending stop-and-go is a pass through the pit lane plus its standing time.

The pit-lane loss comes from, in order: the player's last stop this session (in-lap plus out-lap
against clean laps, which counts the braking into and accelerating out of the pit lane too),
other cars' stops this session (pit-entry to pit-exit only, and their time in the box is unknown,
so the game's usual stop time is assumed: this reads a little low), then the game's rough default. The time in the box is the caller's figure, else the player's last
real stop, else the game's default. The result names which source each figure came from.
"""

from __future__ import annotations

import bisect
import statistics
from dataclasses import dataclass
from typing import Any, Callable

from racing.app.harness.records import EventRecord, ToolResult
from racing.app.harness.repositories.base import LapProfile, LapRecord, PitStopRecord, RaceRepository
from racing.app.harness.services.base import TelemetryService
from racing.app.harness.services.gap import GapService
from racing.common.canonical import DomainName
from racing.common.games import rules_for

STOP_GO_DEFAULT_S = 10.0
# A measured pit-lane loss outside this range is a misread (a garage visit, a retirement), not a stop.
_LOSS_RANGE_S = (2.0, 120.0)
# Below this the player only drove through (a drive-through, or a stop too short to measure).
_REAL_STOP_S = 0.5


@dataclass(frozen=True)
class RacingPace:
    """How long a stretch of track takes at racing speed: from the reference lap's trace, or the
    average speed of a lap when there is no trace."""

    track_length_m: float
    lap_time_s: float
    profile: LapProfile | None = None

    def _time_at(self, distance_m: float) -> float:
        assert self.profile is not None
        dist, times = self.profile.distance_m, self.profile.time_s
        i = bisect.bisect_left(dist, distance_m)
        if i <= 0:
            return times[0] * distance_m / dist[0] if dist[0] > 0 else 0.0
        if i >= len(dist):
            # Between the last trace point and the line: at the lap's closing pace.
            span = self.track_length_m - dist[-1]
            return times[-1] + (self.lap_time_s - times[-1]) * ((distance_m - dist[-1]) / span if span > 0 else 0.0)
        d0, d1, t0, t1 = dist[i - 1], dist[i], times[i - 1], times[i]
        return t0 + (t1 - t0) * (distance_m - d0) / (d1 - d0) if d1 > d0 else t0

    def seconds(self, from_m: float | None, to_m: float | None) -> float | None:
        """Time from ``from_m`` to ``to_m`` into the lap, across the line when ``to_m`` is smaller."""
        if from_m is None or to_m is None or self.track_length_m <= 0 or self.lap_time_s <= 0:
            return None
        if self.profile is None or len(self.profile.distance_m) < 2:
            span = (to_m - from_m) % self.track_length_m
            return span * self.lap_time_s / self.track_length_m
        t_from, t_to = self._time_at(from_m), self._time_at(to_m)
        return t_to - t_from if to_m >= from_m else (self.lap_time_s - t_from) + t_to

    def metres_in(self, seconds: float) -> float:
        """Distance covered at the lap's average speed."""
        return seconds * self.track_length_m / self.lap_time_s


def stop_lane_loss(stop: PitStopRecord, pace: RacingPace, assumed_stationary_s: float) -> float | None:
    """Time a visit lost to the track over the same stretch, without its time in the box."""
    at_speed = pace.seconds(stop.entry_distance_m, stop.exit_distance_m)
    if at_speed is None:
        return None
    stationary = stop.stationary_s if stop.stationary_s is not None else assumed_stationary_s
    loss = (stop.exited_at - stop.entered_at) - stationary - at_speed
    return loss if _LOSS_RANGE_S[0] <= loss <= _LOSS_RANGE_S[1] else None


def stop_laps(stop: PitStopRecord) -> list[int]:
    """The player's laps a stop slowed: the in-lap, and the out-lap when the pit lane crosses the line."""
    if stop.lap is None:
        return []
    crossed = (stop.entry_distance_m is not None and stop.exit_distance_m is not None
               and stop.exit_distance_m < stop.entry_distance_m)
    return [stop.lap, stop.lap + 1] if crossed else [stop.lap]


def clean_lap_s(laps: list[LapRecord], stops: list[PitStopRecord]) -> float | None:
    """Median of the player's valid laps, leaving out lap 1 and every lap a stop slowed."""
    slowed = {n for s in stops if s.is_player for n in stop_laps(s)}
    times = [lap.lap_time_ms / 1000.0 for lap in laps
             if lap.is_valid and lap.lap_time_ms and lap.lap_number > 1 and lap.lap_number not in slowed]
    return statistics.median(times) if times else None


def lap_based_loss(stop: PitStopRecord, laps: list[LapRecord], clean_s: float | None) -> float | None:
    """In-lap (plus out-lap) against clean laps, without the time in the box."""
    by_number = {lap.lap_number: lap.lap_time_ms for lap in laps}
    numbers = stop_laps(stop)
    if clean_s is None or not numbers or stop.stationary_s is None or any(not by_number.get(n) for n in numbers):
        return None
    loss = sum(by_number[n] / 1000.0 for n in numbers) - clean_s * len(numbers) - stop.stationary_s
    return loss if _LOSS_RANGE_S[0] <= loss <= _LOSS_RANGE_S[1] else None


def lane_loss(stops: list[PitStopRecord], pace: RacingPace | None, laps: list[LapRecord], default_s: float,
              default_stationary_s: float) -> tuple[float, str]:
    """(pit-lane loss, its source): the player's last stop, other cars' stops, or the game default."""
    clean_s = clean_lap_s(laps, stops)
    for stop in reversed([s for s in stops if s.is_player]):
        loss = lap_based_loss(stop, laps, clean_s)
        if loss is None and pace is not None:
            loss = stop_lane_loss(stop, pace, 0.0)
        if loss is not None:
            return round(loss, 1), "your last stop this session"
    if pace is not None:
        others = [loss for s in stops if not s.is_player
                  and (loss := stop_lane_loss(s, pace, default_stationary_s)) is not None]
        if others:
            return (round(statistics.median(others), 1),
                    f"other cars' stops this session ({len(others)}; reads a little low)")
    return default_s, "rough default for this game"


def stationary_time(given_s: float | None, stops: list[PitStopRecord], default_s: float) -> tuple[float, str]:
    if given_s is not None:
        return float(given_s), "given"
    own = [s.stationary_s for s in stops if s.is_player and s.stationary_s is not None and s.stationary_s >= _REAL_STOP_S]
    if own:
        return round(own[-1], 1), "your last stop this session"
    return default_s, "rough default for this game"


@dataclass(frozen=True)
class Penalties:
    time_penalty_s: float = 0.0
    drive_throughs: int = 0
    stop_go_s: tuple[float, ...] = ()
    unknown_pending: int = 0  # rF2/LMU report a pending penalty without its kind


def pending_penalties(events: list[EventRecord], last_stop_exit: float | None) -> Penalties:
    """What the player still has to serve, from the session's penalty events."""
    issued = [e for e in events if e.type == "penalty_issued" and e.payload.get("is_player", True) is not False
              and e.payload.get("category") == "penalty"]
    served = [str(e.payload.get("penalty")) for e in events if e.type == "penalty_served"]
    kinds = [str(e.payload.get("penalty")) for e in issued]
    stop_gos = [float(e.payload.get("stop_go_seconds") or STOP_GO_DEFAULT_S)
                for e in issued if e.payload.get("penalty") == "stop_go"]
    time_s = sum(float(e.payload.get("penalty_seconds") or 0.0) for e in issued
                 if e.payload.get("penalty") == "time_penalty"
                 and (last_stop_exit is None or e.created_at > last_stop_exit))
    return Penalties(
        time_penalty_s=time_s,
        drive_throughs=max(0, kinds.count("drive_through") - served.count("drive_through")),
        stop_go_s=tuple(stop_gos[served.count("stop_go"):]),
        unknown_pending=max(0, kinds.count("pending_penalty") - served.count("served_while_stopped")),
    )


def project(entries: list[dict[str, Any]], total_loss_s: float) -> dict[str, Any] | None:
    """Where the player falls among the others once ``total_loss_s`` is added to their gap to the leader."""
    player = next((e for e in entries if e.get("is_player")), None)
    if player is None or player.get("gap_to_leader_s") is None:
        return None
    projected = float(player["gap_to_leader_s"]) + total_loss_s
    others = sorted((e for e in entries if not e.get("is_player") and e.get("gap_to_leader_s") is not None),
                    key=lambda e: float(e["gap_to_leader_s"]))
    ahead = [e for e in others if float(e["gap_to_leader_s"]) <= projected]
    behind = [e for e in others if float(e["gap_to_leader_s"]) > projected]

    def car(e: dict[str, Any] | None, gap: float | None) -> dict[str, Any] | None:
        if e is None or gap is None:
            return None
        return {"driver_name": e.get("driver_name"), "position_now": e.get("position"), "car_index": e.get("car_index"),
                "gap_s": round(gap, 1), "in_pits_now": bool(e.get("in_pits"))}

    nearest_ahead = ahead[-1] if ahead else None
    nearest_behind = behind[0] if behind else None
    return {
        "current_position": player.get("position"),
        "estimated_position": len(ahead) + 1,
        "car_ahead": car(nearest_ahead, projected - float(nearest_ahead["gap_to_leader_s"]) if nearest_ahead else None),
        "car_behind": car(nearest_behind, float(nearest_behind["gap_to_leader_s"]) - projected if nearest_behind else None),
    }


class PitRejoinService(TelemetryService):
    def __init__(self, repo: RaceRepository, *, gap_service: GapService, clock: Callable[[], float] | None = None,
                 stale_threshold_s: float = 5.0) -> None:
        kwargs: dict[str, Any] = {"stale_threshold_s": stale_threshold_s}
        if clock is not None:
            kwargs["clock"] = clock
        super().__init__(repo, **kwargs)
        self._gaps = gap_service

    def _pace(self, session_id: int) -> RacingPace | None:
        sess = self._repo.current(DomainName.SESSION, session_id)
        track_length = sess.state.track_length_m if sess is not None and sess.state is not None else None
        if not track_length:
            return None
        profile = self._repo.reference_lap_profile(session_id)
        if profile is not None:
            return RacingPace(track_length, profile.lap_time_s, profile)
        laps = [lap.lap_time_ms for lap in self._repo.laps(None, session_id=session_id) if lap.is_valid and lap.lap_time_ms]
        return RacingPace(track_length, statistics.median(laps) / 1000.0) if laps else None

    def estimate(self, *, stationary_s: float | None = None) -> ToolResult:
        board = self._gaps.get_leaderboard(top_n=1000, around_player=0)
        if not board.available or board.data is None:
            return board
        session = self._repo.active_session()
        assert session is not None  # the leaderboard read checked it
        rules = rules_for(session.game_id)
        stops = self._repo.pit_stops(session.id)
        pace = self._pace(session.id)
        laps = self._repo.laps(None, session_id=session.id)
        lane_s, lane_src = lane_loss(stops, pace, laps, rules.pit_lane_loss_s, rules.pit_stop_s)
        box_s, box_src = stationary_time(stationary_s, stops, rules.pit_stop_s)
        last_exit = next((s.exited_at for s in reversed(stops) if s.is_player), None)
        pens = pending_penalties(self._repo.events_since(0, session_id=session.id, limit=5000), last_exit)
        penalty_s = pens.time_penalty_s + pens.drive_throughs * lane_s + sum(sg + lane_s for sg in pens.stop_go_s)
        total = lane_s + box_s + penalty_s
        placed = project(board.data["entries"], total)
        if placed is None:
            return ToolResult.unavailable("The player's gap to the leader is not known yet", data_age=board.data_age)
        own = self._repo.current(DomainName.OWN_CAR, session.id)
        distance = own.state.lap_distance_m if own is not None and own.state is not None else None
        rejoin_at = ((distance - pace.metres_in(total)) % pace.track_length_m
                     if pace is not None and distance is not None else None)
        notes = []
        if pens.unknown_pending:
            notes.append("A penalty of unknown kind is pending; it is not included.")
        if pens.drive_throughs or pens.stop_go_s:
            notes.append("Drive-throughs and stop-and-gos are served on separate visits; both are included.")
        return ToolResult.ok({
            **placed,
            "total_time_lost_s": round(total, 1),
            "breakdown": {
                "pit_lane_loss_s": lane_s, "pit_lane_loss_source": lane_src,
                "stationary_s": round(box_s, 1), "stationary_source": box_src,
                "time_penalties_s": pens.time_penalty_s,
                "drive_throughs_pending": pens.drive_throughs,
                "stop_go_pending_s": list(pens.stop_go_s),
                "penalties_s": round(penalty_s, 1),
            },
            "rejoin_lap_distance_m": round(rejoin_at, 1) if rejoin_at is not None else None,
            "notes": notes,
        }, data_age=board.data_age)
