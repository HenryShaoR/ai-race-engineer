"""TyreService: semantic tyre status, degradation rate, and cliff estimation."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository, SampleRecord
from racing.app.harness.services.base import TelemetryService
from racing.common.canonical import DomainName, Provenance, TyreCorner, TyresState
from racing.common.games import LOW_DEG_MIN_LAPS, MODERATE_DEG_MIN_LAPS, rules_for
from racing.common.tyre_sets import TyreSet
from racing.common.units import CORNERS

_METRIC_REASONS: dict[str, str] = {
    "wear_pct": "Game does not expose tyre wear percentage",
    "surface_temp_c": "Game does not expose tyre surface temperature",
    "inner_temp_c": "Game does not expose tyre inner temperature",
    "pressure_psi": "Game does not expose tyre pressure",
    "brake_temp_c": "Game does not expose brake temperature",
    "brake_pad_mm": "Game does not expose brake pad thickness",
}


class _StintPoint(NamedTuple):
    lap: int | None
    tyre_age_laps: int | None
    lap_distance_m: float | None
    max_wear_pct: float


def _stint_points(samples: list[SampleRecord]) -> list[_StintPoint]:
    """The current stint's samples, oldest first: walking back until a different tyre set
    (see TyreSet.replaces) was on the car."""
    points: list[_StintPoint] = []
    later: TyreSet | None = None
    for sample in reversed(samples):
        current = TyreSet.of(sample.tyres)
        if current is None:
            continue
        if later is not None and later.replaces(current):
            break
        lap_dist = sample.own_car.lap_distance_m if sample.own_car is not None else None
        points.append(_StintPoint(sample.lap_number, current.age_laps, lap_dist, current.max_wear_pct))
        later = current.known_from(later)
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
            delta_wear = max(0.0, points[-1].max_wear_pct - points[0].max_wear_pct)
            if delta_wear > 0.0:
                return round(delta_wear / lap_span, 3)
    if current_age_laps is not None and current_age_laps > 0 and current_max_wear > 0.0:
        return round(current_max_wear / current_age_laps, 3)
    return None


_TYRE_UNITS = {
    "wear": "%",
    "temp": "C",
    "pressure": "psi",
    "brake_temp": "C",
    "brake_pad": "mm",
    "wear_rate": "%/lap",
}


@dataclass(frozen=True)
class TyreStatus:
    """The tyre set on the car, each corner's metrics and the wear outlook."""

    session_id: int
    lap: int | None
    compound: str | None
    actual_compound: str | None
    visual_compound: str | None
    age_laps: int | None
    corners: dict[str, dict[str, Any]]
    wear_summary: dict[str, Any]  # most worn corner, rate and laps to the cliff, or why not available
    telemetry: dict[str, Any]

    @property
    def laps_to_cliff(self) -> float | None:
        return self.wear_summary.get("estimated_laps_to_cliff")

    def to_tool_result(self) -> ToolResult:
        data = {
            "session_id": self.session_id,
            "lap": self.lap,
            "compound": self.compound,
            "actual_compound": self.actual_compound,
            "visual_compound": self.visual_compound,
            "age_laps": self.age_laps,
            "corners": self.corners,
            "wear_summary": self.wear_summary,
            "units": dict(_TYRE_UNITS),
            "telemetry": self.telemetry,
        }
        return ToolResult.ok(data, data_age=self.telemetry["data_age_s"])


def _exposes_tyres(caps: Mapping[str, Provenance]) -> bool:
    """Any tyre field available (a session that lists none is not ruled out)."""
    tyre_fields = [k for k in caps if k.startswith("tyres.")]
    return not tyre_fields or any(caps[k] != Provenance.UNAVAILABLE for k in tyre_fields)


class TyreService(TelemetryService):
    """Computes semantic tyre status, wear rate, and estimated laps to cliff."""

    def __init__(
        self,
        repo: RaceRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        wear_cliff_pct: float | None = None,
    ) -> None:
        super().__init__(repo, clock=clock, stale_threshold_s=stale_threshold_s)
        # None -> per-game cliff from racing.common.games
        self._wear_cliff_override = float(wear_cliff_pct) if wear_cliff_pct is not None else None

    def tyre_status(self) -> TyreStatus | ToolResult:
        """Four-corner tyre conditions and wear outlook, or why they are unavailable."""
        read = self._read(
            DomainName.TYRES,
            capability=_exposes_tyres,
            unsupported="Game does not expose tyre telemetry",
            missing="Tyre telemetry is unavailable for this session",
        )
        if isinstance(read, ToolResult):
            return read
        session, caps = read.session, read.caps
        tyres: TyresState = read.state
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        current_lap = own_snap.state.current_lap if own_snap is not None and own_snap.state is not None else None

        corners_out: dict[str, dict[str, Any]] = {}
        available_wears: dict[str, float] = {}
        for corner_name in CORNERS:
            corners_out[corner_name], wear = _corner(getattr(tyres, corner_name), corner_name, caps)
            if wear is not None:
                available_wears[corner_name] = wear
        return TyreStatus(
            session_id=session.id,
            lap=current_lap,
            compound=tyres.visual_compound or tyres.compound,
            actual_compound=tyres.compound,
            visual_compound=tyres.visual_compound,
            age_laps=tyres.age_laps,
            corners=corners_out,
            wear_summary=(
                self._wear_summary(session, tyres, available_wears) if available_wears else _no_wear_summary(caps)
            ),
            telemetry=read.health,
        )

    def get_tyre_status(self) -> ToolResult:
        """Return four-corner tyre conditions, trend, and estimated laps to cliff."""
        status = self.tyre_status()
        return status if isinstance(status, ToolResult) else status.to_tool_result()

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


def _no_wear_summary(caps: Mapping[str, Provenance]) -> dict[str, Any]:
    wear_capable = any(caps.get(f"tyres.{c}.wear_pct", Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE for c in CORNERS)
    return {
        "available": False,
        "provenance": Provenance.NATIVE.value if wear_capable else Provenance.UNAVAILABLE.value,
        "reason": "Tyre wear values not yet received" if wear_capable else _METRIC_REASONS["wear_pct"],
    }


def _trend(stint_laps: float) -> str:
    """Degradation class from how many laps a fresh set lasts to the cliff."""
    if stint_laps > LOW_DEG_MIN_LAPS:
        return "low_deg"
    return "moderate_deg" if stint_laps >= MODERATE_DEG_MIN_LAPS else "high_deg"


def _corner(corner: TyreCorner, name: str, caps: Mapping[str, Provenance]) -> tuple[dict[str, Any], float | None]:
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
