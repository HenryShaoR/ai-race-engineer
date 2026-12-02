"""FuelService: fuel load, derived burn per lap, remaining range, and finish margin."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import LapRecord, SampleRecord
from racing.app.harness.services.base import TelemetryService
from racing.common.canonical import DomainName, FuelState, Provenance, SessionType
from racing.common.games import is_refueling_allowed
from racing.common.race_math import lap_fraction, timed_laps_remaining
from racing.common.race_math import race_laps_remaining as race_laps_left
from racing.common.units import ms_to_s


def _derive_burn_from_laps(laps: list[LapRecord]) -> tuple[float | None, int]:
    all_valid: list[tuple[LapRecord, float]] = []
    contiguous: list[tuple[LapRecord, float]] = []
    prev_lap: LapRecord | None = None

    for lap in laps:
        if not lap.is_valid:
            prev_lap = lap
            continue
        if lap.fuel_start_kg is None or lap.fuel_end_kg is None:
            prev_lap = lap
            continue
        delta = lap.fuel_start_kg - lap.fuel_end_kg
        if not (0.05 < delta < 25.0):
            prev_lap = lap
            continue

        all_valid.append((lap, delta))
        has_flashback_gap = (
            prev_lap is not None
            and prev_lap.lap_number == lap.lap_number - 1
            and prev_lap.fuel_end_kg is not None
            and (prev_lap.fuel_end_kg - lap.fuel_start_kg) > 0.25
        )
        if not has_flashback_gap:
            contiguous.append((lap, delta))
        prev_lap = lap

    if contiguous:
        gt1 = [delta for lap, delta in contiguous if lap.lap_number > 1]
        if gt1:
            gt1_med = median(gt1)
            selected = [
                delta
                for lap, delta in contiguous
                if lap.lap_number > 1 or delta >= 0.65 * gt1_med
            ]
        else:
            selected = [delta for _, delta in contiguous]
    else:
        selected = [delta for _, delta in all_valid]

    if not selected:
        return None, 0
    recent = selected[-5:]
    return round(sum(recent) / len(recent), 3), len(recent)


def _derive_burn_from_samples(
    samples: list[SampleRecord],
    current_lap: int | None,
    track_length_m: float | None,
) -> float | None:
    if current_lap is None or track_length_m is None or track_length_m <= 0.0:
        return None
    lap_points: list[tuple[float, float]] = []
    for sample in samples:
        if sample.lap_number != current_lap:
            continue
        if sample.own_car is None or sample.fuel is None:
            continue
        if sample.own_car.in_pits:
            continue
        if sample.own_car.lap_distance_m is None or sample.fuel.fuel_in_tank_kg is None:
            continue
        lap_points.append((sample.own_car.lap_distance_m, sample.fuel.fuel_in_tank_kg))

    if len(lap_points) < 2:
        return None
    start_dist, start_fuel = lap_points[0]
    end_dist, end_fuel = lap_points[-1]
    dist_delta = end_dist - start_dist
    fuel_delta = start_fuel - end_fuel
    if dist_delta >= 0.25 * track_length_m and 0.02 < fuel_delta < 25.0:
        return round(fuel_delta * (track_length_m / dist_delta), 3)
    return None


def derive_energy_per_lap(boundary: list[SampleRecord]) -> tuple[float | None, int]:
    """Virtual energy (% points) used per completed lap, from each lap's first and last sample.

    Laps where energy rose (a pit refill) or that touched the pits are skipped, the lap in
    progress is ignored, and lap 1 (standing start) only counts when it is the only lap.
    """
    energy: dict[int, list[float]] = {}
    pitted: set[int] = set()
    for sample in boundary:
        if sample.lap_number is None or sample.fuel is None or sample.fuel.virtual_energy_pct is None:
            continue
        energy.setdefault(sample.lap_number, []).append(float(sample.fuel.virtual_energy_pct))
        if sample.own_car is not None and sample.own_car.in_pits:
            pitted.add(sample.lap_number)
    if not energy:
        return None, 0
    current = max(energy)
    used: list[tuple[int, float]] = []
    for lap, values in sorted(energy.items()):
        if lap == current or len(values) < 2 or lap in pitted:
            continue
        delta = values[0] - values[-1]
        if 0.05 < delta < 50.0:
            used.append((lap, delta))
    selected = [d for lap, d in used if lap > 1] or [d for _, d in used]
    if not selected:
        return None, 0
    recent = selected[-5:]
    return round(sum(recent) / len(recent), 3), len(recent)


def _reference_lap_s(laps: list[LapRecord]) -> float | None:
    """Median of the recent valid lap times, in seconds (robust to pit and slow laps)."""
    times = [lap.lap_time_ms for lap in laps if lap.is_valid and lap.lap_time_ms and lap.lap_time_ms > 0]
    return round(ms_to_s(median(times[-5:])), 3) if times else None


@dataclass(frozen=True)
class BurnEstimate:
    """Fuel used per lap and where the figure came from."""

    kg_per_lap: float | None = None
    sample_laps: int = 0
    source: str | None = None  # "completed_laps" | "current_lap_samples"


@dataclass(frozen=True)
class RaceLapsLeft:
    """Laps left in the race, how they were worked out, and whether the race is already done."""

    laps: float | None = None
    source: str | None = None  # "lap_count" | "timed_estimate"
    completed: bool = False


@dataclass(frozen=True)
class FuelRange:
    """Laps the fuel lasts, its provenance, and why it is unavailable when it is."""

    laps: float | None
    provenance: str
    reason: str | None = None


@dataclass(frozen=True)
class FinishMargin:
    """Laps of fuel beyond the finish, and what to do about a shortfall."""

    margin_laps: float | None = None
    margin_laps_provenance: str = Provenance.UNAVAILABLE.value
    fuel_saving_needed: bool | None = None
    pit_needed_for_fuel: bool | None = None
    fuel_needed_to_finish_kg: float | None = None


_FUEL_UNITS = {"mass": "kg", "burn_rate": "kg/lap", "range": "laps"}


@dataclass(frozen=True)
class FuelStatus:
    """Fuel load, burn, range and finish margin; virtual energy where the game has it (LMU)."""

    session_id: int
    lap: int | None
    fuel_in_tank_kg: float
    fuel_capacity_kg: float | None
    fuel_remaining_laps: float | None
    remaining_laps_provenance: str
    remaining_laps_reason: str | None
    derived_remaining_laps: float | None
    burn_per_lap_kg: float | None
    burn_source: str | None
    burn_sample_laps: int
    race_laps_remaining: float | None
    race_laps_remaining_source: str | None
    finish: FinishMargin
    refueling_allowed: bool
    energy: dict[str, Any] | None  # None when the game has no virtual energy
    limiting_resource: str | None
    telemetry: dict[str, Any]

    @property
    def burn_per_lap_provenance(self) -> str:
        return Provenance.DERIVED.value if self.burn_per_lap_kg is not None else Provenance.UNAVAILABLE.value

    def to_tool_result(self) -> ToolResult:
        data: dict[str, Any] = {
            "session_id": self.session_id,
            "lap": self.lap,
            "fuel_in_tank_kg": self.fuel_in_tank_kg,
            "fuel_capacity_kg": self.fuel_capacity_kg,
            "fuel_remaining_laps": self.fuel_remaining_laps,
            "remaining_laps_provenance": self.remaining_laps_provenance,
            "remaining_laps_reason": self.remaining_laps_reason,
            "derived_remaining_laps": self.derived_remaining_laps,
            "burn_per_lap_kg": self.burn_per_lap_kg,
            "burn_per_lap_provenance": self.burn_per_lap_provenance,
            "burn_source": self.burn_source,
            "burn_sample_laps": self.burn_sample_laps,
            "race_laps_remaining": self.race_laps_remaining,
            "race_laps_remaining_source": self.race_laps_remaining_source,
            "margin_laps": self.finish.margin_laps,
            "margin_laps_provenance": self.finish.margin_laps_provenance,
            "refueling_allowed": self.refueling_allowed,
            "fuel_saving_needed": self.finish.fuel_saving_needed,
            "pit_needed_for_fuel": self.finish.pit_needed_for_fuel,
            "fuel_needed_to_finish_kg": self.finish.fuel_needed_to_finish_kg,
            "units": dict(_FUEL_UNITS),
            "telemetry": self.telemetry,
        }
        if self.energy is not None:
            data["energy"] = self.energy
            data["limiting_resource"] = self.limiting_resource
        return ToolResult.ok(data, data_age=self.telemetry["data_age_s"])


class FuelService(TelemetryService):
    """Computes current fuel load, burn rate per lap, range, and race-distance margin."""

    def fuel_status(self) -> FuelStatus | ToolResult:
        """Fuel in tank, burn per lap, remaining laps and race finish margin, or why they are unavailable."""
        read = self._read(
            DomainName.FUEL,
            capability="fuel.fuel_in_tank_kg",
            unsupported="Game does not expose fuel level telemetry",
            missing="No fuel telemetry received yet",
            ready=lambda s: s.fuel_in_tank_kg is not None,
        )
        if isinstance(read, ToolResult):
            return read
        session = read.session
        fuel: FuelState = read.state
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        sess_snap = self._repo.current(DomainName.SESSION, session.id)
        own_car = own_snap.state if own_snap is not None else None
        sess_state = sess_snap.state if sess_snap is not None else None
        current_lap = own_car.current_lap if own_car is not None else None
        track_length_m = sess_state.track_length_m if sess_state is not None else None

        laps = self._repo.laps(n=8, session_id=session.id)
        burn = self._burn(session.id, laps, current_lap, track_length_m)
        assert fuel.fuel_in_tank_kg is not None  # the ready= check above
        fuel_in_tank_kg = round(float(fuel.fuel_in_tank_kg), 3)
        derived_remaining_laps = (
            round(fuel_in_tank_kg / burn.kg_per_lap, 2)
            if (burn.kg_per_lap is not None and burn.kg_per_lap > 0.0)
            else None
        )
        fraction = lap_fraction(own_car.lap_distance_m if own_car is not None else None, track_length_m)
        race = _race_laps(session, sess_state, laps, current_lap, fraction)
        fuel_range = _fuel_range(session, fuel, derived_remaining_laps, race.laps)
        refueling_allowed = is_refueling_allowed(session.game_id)
        energy = self._energy_status(session, fuel, race.laps, fuel_range.laps)
        return FuelStatus(
            session_id=session.id,
            lap=current_lap,
            fuel_in_tank_kg=fuel_in_tank_kg,
            fuel_capacity_kg=round(float(fuel.fuel_capacity_kg), 2) if fuel.fuel_capacity_kg is not None else None,
            fuel_remaining_laps=fuel_range.laps,
            remaining_laps_provenance=fuel_range.provenance,
            remaining_laps_reason=fuel_range.reason,
            derived_remaining_laps=derived_remaining_laps,
            burn_per_lap_kg=burn.kg_per_lap,
            burn_source=burn.source,
            burn_sample_laps=burn.sample_laps,
            race_laps_remaining=race.laps,
            race_laps_remaining_source=race.source,
            finish=_finish_margin(
                fuel, race.laps, fuel_range.laps, race.completed, burn.kg_per_lap, refueling_allowed
            ),
            refueling_allowed=refueling_allowed,
            energy=energy,
            limiting_resource=energy.pop("limiting_resource") if energy is not None else None,
            telemetry=read.health,
        )

    def get_fuel_status(self) -> ToolResult:
        """Return fuel in tank, burn per lap, remaining laps, and race finish margin."""
        status = self.fuel_status()
        return status if isinstance(status, ToolResult) else status.to_tool_result()

    def _burn(
        self, session_id: int, laps: list[LapRecord], current_lap: int | None, track_length_m: float | None
    ) -> BurnEstimate:
        """Burn per lap from completed laps, else from this lap's samples."""
        burn, sample_laps = _derive_burn_from_laps(laps)
        if burn is not None:
            return BurnEstimate(burn, sample_laps, "completed_laps")
        samples = self._repo.samples(limit=120, session_id=session_id)
        burn = _derive_burn_from_samples(samples, current_lap, track_length_m)
        return BurnEstimate(burn, sample_laps, "current_lap_samples" if burn is not None else None)

    def _energy_status(
        self,
        session: Any,
        fuel: FuelState,
        race_laps_remaining: float | None,
        fuel_remaining_laps: float | None,
    ) -> dict[str, Any] | None:
        """Virtual energy (LMU): level, use per lap, range and finish margin, or None."""
        if session.capabilities.get("fuel.virtual_energy_pct", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE:
            return None
        level = fuel.virtual_energy_pct
        if level is None:
            return {"available": False, "reason": "No virtual energy telemetry received yet",
                    "limiting_resource": None}
        per_lap, sample_laps = derive_energy_per_lap(self._repo.lap_boundary_samples(session_id=session.id))
        remaining = round(float(level) / per_lap, 2) if per_lap else None
        margin = (
            round(remaining - race_laps_remaining, 2)
            if remaining is not None and race_laps_remaining is not None
            else None
        )
        limiting: str | None = None
        if remaining is not None and fuel_remaining_laps is not None:
            limiting = "energy" if remaining < fuel_remaining_laps else "fuel"
        elif remaining is not None:
            limiting = "energy"
        return {
            "available": True,
            "virtual_energy_pct": round(float(level), 2),
            "energy_per_lap_pct": per_lap,
            "energy_per_lap_provenance": (
                Provenance.DERIVED.value if per_lap is not None else Provenance.UNAVAILABLE.value
            ),
            "energy_sample_laps": sample_laps,
            "energy_remaining_laps": remaining,
            "energy_margin_laps": margin,
            "energy_saving_needed": (margin < 0.0) if margin is not None else None,
            "reason": None if per_lap is not None else "Need a completed clean lap to measure energy use",
            "units": {"level": "% of allowance", "use": "%/lap", "range": "laps"},
            "limiting_resource": limiting,
        }


def _race_laps(
    session: Any, sess_state: Any, laps: list[LapRecord], current_lap: int | None, fraction: float
) -> RaceLapsLeft:
    """Race laps left: lap-count races, else a timed-race estimate."""
    total_laps = sess_state.total_laps if sess_state is not None else None
    if total_laps is not None and total_laps > 0 and current_lap is not None:
        completed = session.ended_at is not None or any(lap.lap_number >= total_laps for lap in laps)
        remaining = 0.0 if completed else round(race_laps_left(total_laps, current_lap, fraction), 2)
        return RaceLapsLeft(remaining, "lap_count", completed)
    if (
        session.session_type == SessionType.RACE
        and sess_state is not None
        and sess_state.session_time_left_s is not None
        and session.ended_at is None
    ):
        # Timed race (common in endurance): estimate from the clock and recent pace.
        lap_s = _reference_lap_s(laps)
        if lap_s is not None and lap_s > 0.0:
            remaining = timed_laps_remaining(float(sess_state.session_time_left_s), lap_s, fraction) + float(
                sess_state.additional_laps or 0
            )
            return RaceLapsLeft(remaining, "timed_estimate")
    return RaceLapsLeft()


def _fuel_range(
    session: Any, fuel: FuelState, derived: float | None, race_laps_remaining: float | None
) -> FuelRange:
    """Laps of fuel left; the game's own value comes first."""
    native = session.capabilities.get("fuel.fuel_remaining_laps", Provenance.UNAVAILABLE) == Provenance.NATIVE
    if native and fuel.fuel_remaining_laps is not None:
        return FuelRange(round(float(fuel.fuel_remaining_laps), 2), Provenance.NATIVE.value)
    if derived is not None:
        return FuelRange(derived, Provenance.DERIVED.value)
    if fuel.fuel_margin_laps is not None and race_laps_remaining is not None:
        return FuelRange(round(max(0.0, race_laps_remaining + float(fuel.fuel_margin_laps)), 2), Provenance.DERIVED.value)
    return FuelRange(None, Provenance.UNAVAILABLE.value, "Insufficient clean lap history to derive fuel burn per lap")


def _finish_margin(
    fuel: FuelState,
    race_laps_remaining: float | None,
    remaining_laps: float | None,
    race_completed: bool,
    burn_per_lap_kg: float | None,
    refueling_allowed: bool,
) -> FinishMargin:
    """Laps of fuel beyond the finish, and what to do about a shortfall."""
    if fuel.fuel_margin_laps is not None:
        margin, provenance = round(float(fuel.fuel_margin_laps), 2), Provenance.NATIVE.value
    elif race_laps_remaining is not None and remaining_laps is not None:
        margin, provenance = round(remaining_laps - race_laps_remaining, 2), Provenance.DERIVED.value
    else:
        return FinishMargin()
    short = False if race_completed else margin < 0.0
    needed = None
    if burn_per_lap_kg is not None:
        needed = 0.0 if race_completed else round(max(0.0, -margin * burn_per_lap_kg), 2)
    return FinishMargin(
        margin_laps=margin,
        margin_laps_provenance=provenance,
        fuel_saving_needed=short,
        pit_needed_for_fuel=short and refueling_allowed,
        fuel_needed_to_finish_kg=needed,
    )
