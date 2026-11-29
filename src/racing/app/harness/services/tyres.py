"""TyreService: semantic tyre status, degradation rate, and cliff estimation."""

from __future__ import annotations

import time
from typing import Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository, SampleRecord
from racing.app.harness.services.health import enrich_capabilities, telemetry_health
from racing.common.canonical import DomainName, Provenance, TyreCorner, TyresState
from racing.common.games import LOW_DEG_MIN_LAPS, MODERATE_DEG_MIN_LAPS, rules_for

_CORNERS: tuple[str, ...] = ("fl", "fr", "rl", "rr")
_METRIC_REASONS: dict[str, str] = {
    "wear_pct": "Game does not expose tyre wear percentage",
    "surface_temp_c": "Game does not expose tyre surface temperature",
    "inner_temp_c": "Game does not expose tyre inner temperature",
    "pressure_psi": "Game does not expose tyre pressure",
    "brake_temp_c": "Game does not expose brake temperature",
    "brake_pad_mm": "Game does not expose brake pad thickness",
}


def _max_corner_wear(tyres: TyresState | None) -> float | None:
    if tyres is None:
        return None
    wears = [
        getattr(tyres, corner).wear_pct
        for corner in _CORNERS
        if getattr(tyres, corner).wear_pct is not None
    ]
    return max(wears) if wears else None


_StintPoint = tuple[int | None, int | None, float | None, float]  # lap, tyre age, lap distance, max wear


def _stint_points(samples: list[SampleRecord]) -> list[_StintPoint]:
    """The current stint's samples, oldest first: walking back until the compound changes,
    the tyres get older (a fresh set was fitted after), or wear drops by more than 5 points."""
    points: list[_StintPoint] = []
    prev_compound: str | None = None
    prev_age: int | None = None
    prev_wear: float | None = None
    for sample in reversed(samples):
        max_wear = _max_corner_wear(sample.tyres)
        if max_wear is None:
            continue
        compound = sample.tyres.visual_compound or sample.tyres.compound
        age = sample.tyres.age_laps
        if (
            (prev_compound is not None and compound is not None and compound != prev_compound)
            or (prev_age is not None and age is not None and age > prev_age)
            or (prev_wear is not None and max_wear > prev_wear + 5.0)
        ):
            break
        lap_dist = sample.own_car.lap_distance_m if sample.own_car is not None else None
        points.append((sample.lap_number, age, lap_dist, max_wear))
        prev_compound = compound if compound is not None else prev_compound
        prev_age = age if age is not None else prev_age
        prev_wear = max_wear
    points.reverse()
    return points


def _lap_span(start: _StintPoint, end: _StintPoint, track_length_m: float | None) -> float | None:
    """Laps between two stint points: fractional from lap distance, else whole tyre-age or lap counts."""
    start_lap, start_age, start_dist, _ = start
    end_lap, end_age, end_dist, _ = end
    lap_diff = (end_lap - start_lap) if (start_lap is not None and end_lap is not None) else None
    age_diff = (end_age - start_age) if (start_age is not None and end_age is not None) else None
    if (
        lap_diff is not None
        and track_length_m is not None
        and track_length_m > 0.0
        and start_dist is not None
        and end_dist is not None
    ):
        whole_laps = age_diff if (age_diff is not None and age_diff > lap_diff) else lap_diff
        frac_span = whole_laps + (end_dist / track_length_m) - (start_dist / track_length_m)
        if frac_span >= 1.0:
            return frac_span
    if age_diff is not None and age_diff >= 1:
        return float(age_diff)
    if lap_diff is not None and lap_diff >= 1:
        return float(lap_diff)
    return None


def _compute_wear_rate(
    samples: list[SampleRecord],
    current_max_wear: float,
    current_age_laps: int | None,
    *,
    track_length_m: float | None = None,
) -> float | None:
    """Derive tyre wear rate (%/lap) over the current stint from downsampled history."""
    points = _stint_points(samples)
    if len(points) >= 2:
        lap_span = _lap_span(points[0], points[-1], track_length_m)
        if lap_span is not None and lap_span >= 1.0:
            delta_wear = max(0.0, points[-1][3] - points[0][3])
            if delta_wear > 0.0:
                return round(delta_wear / lap_span, 3)
    if current_age_laps is not None and current_age_laps > 0 and current_max_wear > 0.0:
        return round(current_max_wear / current_age_laps, 3)
    return None


class TyreService:
    """Computes semantic tyre status, wear rate, and estimated laps to cliff."""

    def __init__(
        self,
        repo: RaceRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        wear_cliff_pct: float | None = None,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)
        # None -> per-game cliff from racing.common.games
        self._wear_cliff_override = float(wear_cliff_pct) if wear_cliff_pct is not None else None

    def get_tyre_status(self) -> ToolResult:
        """Return four-corner tyre conditions, trend, and estimated laps to cliff."""
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        tyres_snap = self._repo.current(DomainName.TYRES, session.id)
        if tyres_snap is None or tyres_snap.state is None:
            health = telemetry_health(self._repo, now, self._stale_threshold_s)
            return ToolResult.unavailable(
                "Tyre telemetry is unavailable for this session",
                data_age=health["data_age_s"],
            )

        caps = enrich_capabilities(session.capabilities)
        tyre_fields = [k for k in caps if k.startswith("tyres.")]
        if tyre_fields and all(caps[k] == Provenance.UNAVAILABLE for k in tyre_fields):
            health = telemetry_health(
                self._repo, now, self._stale_threshold_s, tyres_snap.updated_at
            )
            return ToolResult.unavailable(
                "Game does not expose tyre telemetry",
                data_age=health["data_age_s"],
            )

        tyres: TyresState = tyres_snap.state
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        current_lap = (
            own_snap.state.current_lap
            if own_snap is not None and own_snap.state is not None
            else None
        )
        health = telemetry_health(
            self._repo, now, self._stale_threshold_s, tyres_snap.updated_at
        )

        corners_out: dict[str, dict[str, Any]] = {}
        available_wears: dict[str, float] = {}
        for corner_name in _CORNERS:
            corners_out[corner_name], wear = _corner(getattr(tyres, corner_name), corner_name, caps)
            if wear is not None:
                available_wears[corner_name] = wear
        if available_wears:
            wear_summary = self._wear_summary(session, tyres, available_wears)
        else:
            wear_capable = any(
                caps.get(f"tyres.{c}.wear_pct", Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE for c in _CORNERS
            )
            wear_summary = {
                "available": False,
                "provenance": Provenance.NATIVE.value if wear_capable else Provenance.UNAVAILABLE.value,
                "reason": "Tyre wear values not yet received" if wear_capable else _METRIC_REASONS["wear_pct"],
            }

        data = {
            "session_id": session.id,
            "lap": current_lap,
            "compound": tyres.visual_compound or tyres.compound,
            "actual_compound": tyres.compound,
            "visual_compound": tyres.visual_compound,
            "age_laps": tyres.age_laps,
            "corners": corners_out,
            "wear_summary": wear_summary,
            "units": {
                "wear": "%",
                "temp": "C",
                "pressure": "psi",
                "brake_temp": "C",
                "brake_pad": "mm",
                "wear_rate": "%/lap",
            },
            "telemetry": health,
        }
        return ToolResult.ok(data, data_age=health["data_age_s"])

    def _wear_summary(self, session: Any, tyres: TyresState, wears: dict[str, float]) -> dict[str, Any]:
        """The most worn corner, its wear rate over the stint and the laps left to the game's wear cliff."""
        wear_cliff_pct = (
            self._wear_cliff_override
            if self._wear_cliff_override is not None
            else rules_for(session.game_id).tyre_wear_cliff_pct
        )
        max_corner = max(wears, key=lambda k: wears[k])
        max_wear = wears[max_corner]
        sess_snap = self._repo.current(DomainName.SESSION, session.id)
        track_length_m = (
            sess_snap.state.track_length_m if sess_snap is not None and sess_snap.state is not None else None
        )
        samples = self._repo.lap_boundary_samples(session_id=session.id) or self._repo.samples(
            limit=240, session_id=session.id
        )
        wear_rate = _compute_wear_rate(samples, max_wear, tyres.age_laps, track_length_m=track_length_m)
        if wear_rate is not None and wear_rate > 0.0:
            laps_to_cliff: float | None = round(max(0.0, (wear_cliff_pct - max_wear) / wear_rate), 1)
            trend = _trend(wear_cliff_pct / wear_rate)
        else:
            laps_to_cliff, trend = None, "insufficient_history"
        return {
            "available": True,
            "max_wear_corner": max_corner,
            "max_wear_pct": max_wear,
            "wear_rate_pct_per_lap": wear_rate,
            "estimated_laps_to_cliff": laps_to_cliff,
            "wear_cliff_pct": wear_cliff_pct,
            "trend": trend,
        }


def _trend(stint_laps: float) -> str:
    """Degradation class from how many laps a fresh set lasts to the cliff."""
    if stint_laps > LOW_DEG_MIN_LAPS:
        return "low_deg"
    return "moderate_deg" if stint_laps >= MODERATE_DEG_MIN_LAPS else "high_deg"


def _corner(corner: TyreCorner, name: str, caps: dict[str, Provenance]) -> tuple[dict[str, Any], float | None]:
    """One corner's metrics (a value, or why it is unavailable) and its wear if known."""
    out: dict[str, Any] = {}
    wear: float | None = None
    for metric, default_reason in _METRIC_REASONS.items():
        prov = caps.get(f"tyres.{name}.{metric}", Provenance.UNAVAILABLE)
        raw_val = getattr(corner, metric)
        if prov == Provenance.UNAVAILABLE:
            out[metric] = {"available": False, "provenance": Provenance.UNAVAILABLE.value, "reason": default_reason}
        elif raw_val is None:
            out[metric] = {"available": False, "provenance": prov.value,
                           "reason": f"{metric} telemetry not yet received"}
        else:
            out[metric] = round(float(raw_val), 2)
            if metric == "wear_pct":
                wear = out[metric]
    return out, wear
