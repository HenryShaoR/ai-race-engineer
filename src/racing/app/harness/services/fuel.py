"""FuelService: fuel load, derived burn per lap, remaining range, and finish margin."""

from __future__ import annotations

from statistics import median
import time
from typing import Any, Callable

from racing.app.harness.repositories.base import LapRecord, RaceRepository, SampleRecord
from racing.app.harness.services.capabilities import enrich_capabilities, telemetry_health
from racing.common.canonical import DomainName, FuelState, Provenance, ToolResult
from racing.common.game_prompts import is_refueling_allowed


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


class FuelService:
    """Computes current fuel load, burn rate per lap, range, and race-distance margin."""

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

    def get_fuel_status(self) -> ToolResult:
        """Return fuel in tank, burn per lap, remaining laps, and race finish margin."""
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        if caps.get("fuel.fuel_in_tank_kg", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE:
            health = telemetry_health(self._repo, now, self._stale_threshold_s)
            return ToolResult.unavailable(
                "Game does not expose fuel level telemetry",
                data_age=health["data_age_s"],
            )

        fuel_snap = self._repo.current(DomainName.FUEL, session.id)
        if (
            fuel_snap is None
            or fuel_snap.state is None
            or fuel_snap.state.fuel_in_tank_kg is None
        ):
            health = telemetry_health(
                self._repo,
                now,
                self._stale_threshold_s,
                fuel_snap.updated_at if fuel_snap is not None else None,
            )
            return ToolResult.unavailable(
                "No fuel telemetry received yet",
                data_age=health["data_age_s"],
            )

        fuel: FuelState = fuel_snap.state
        health = telemetry_health(
            self._repo, now, self._stale_threshold_s, fuel_snap.updated_at
        )
        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        sess_snap = self._repo.current(DomainName.SESSION, session.id)

        own_car = own_snap.state if own_snap is not None else None
        sess_state = sess_snap.state if sess_snap is not None else None
        current_lap = own_car.current_lap if own_car is not None else None
        track_length_m = sess_state.track_length_m if sess_state is not None else None
        total_laps = sess_state.total_laps if sess_state is not None else None

        laps = self._repo.laps(n=8, session_id=session.id)
        burn_per_lap_kg, burn_sample_laps = _derive_burn_from_laps(laps)
        burn_source = "completed_laps" if burn_per_lap_kg is not None else None
        if burn_per_lap_kg is None:
            samples = self._repo.samples(limit=120, session_id=session.id)
            burn_per_lap_kg = _derive_burn_from_samples(
                samples, current_lap, track_length_m
            )
            if burn_per_lap_kg is not None:
                burn_source = "current_lap_samples"

        fuel_in_tank_kg = round(float(fuel.fuel_in_tank_kg), 3)
        derived_remaining_laps = (
            round(fuel_in_tank_kg / burn_per_lap_kg, 2)
            if (burn_per_lap_kg is not None and burn_per_lap_kg > 0.0)
            else None
        )

        race_completed = False
        race_laps_remaining: float | None = None
        if total_laps is not None and total_laps > 0 and current_lap is not None:
            race_completed = session.ended_at is not None or any(
                lap.lap_number >= total_laps for lap in laps
            )
            if race_completed:
                race_laps_remaining = 0.0
            else:
                lap_fraction = 0.0
                if (
                    own_car is not None
                    and own_car.lap_distance_m is not None
                    and track_length_m is not None
                    and track_length_m > 0.0
                ):
                    lap_fraction = min(1.0, max(0.0, own_car.lap_distance_m / track_length_m))
                race_laps_remaining = round(
                    max(0.0, (total_laps - current_lap + 1) - lap_fraction), 2
                )

        native_rem_cap = session.capabilities.get(
            "fuel.fuel_remaining_laps", Provenance.UNAVAILABLE
        )
        if native_rem_cap == Provenance.NATIVE and fuel.fuel_remaining_laps is not None:
            remaining_laps: float | None = round(float(fuel.fuel_remaining_laps), 2)
            remaining_prov = Provenance.NATIVE.value
            remaining_reason: str | None = None
        elif derived_remaining_laps is not None:
            remaining_laps = derived_remaining_laps
            remaining_prov = Provenance.DERIVED.value
            remaining_reason = None
        elif fuel.fuel_margin_laps is not None and race_laps_remaining is not None:
            remaining_laps = round(
                max(0.0, race_laps_remaining + float(fuel.fuel_margin_laps)), 2
            )
            remaining_prov = Provenance.DERIVED.value
            remaining_reason = None
        else:
            remaining_laps = None
            remaining_prov = Provenance.UNAVAILABLE.value
            remaining_reason = (
                "Insufficient clean lap history to derive fuel burn per lap"
            )

        refueling_allowed = is_refueling_allowed(session.game_id)
        margin_laps: float | None = None
        margin_prov: str = Provenance.UNAVAILABLE.value
        fuel_saving_needed: bool | None = None
        pit_needed_for_fuel: bool | None = None
        fuel_needed_to_finish_kg: float | None = None

        if fuel.fuel_margin_laps is not None:
            margin_laps = round(float(fuel.fuel_margin_laps), 2)
            margin_prov = Provenance.NATIVE.value
        elif race_laps_remaining is not None and remaining_laps is not None:
            margin_laps = round(remaining_laps - race_laps_remaining, 2)
            margin_prov = Provenance.DERIVED.value

        if margin_laps is not None:
            short_on_fuel = False if race_completed else (margin_laps < 0.0)
            fuel_saving_needed = short_on_fuel
            pit_needed_for_fuel = short_on_fuel and refueling_allowed
            if burn_per_lap_kg is not None:
                fuel_needed_to_finish_kg = (
                    0.0
                    if race_completed
                    else round(max(0.0, -margin_laps * burn_per_lap_kg), 2)
                )

        data: dict[str, Any] = {
            "session_id": session.id,
            "lap": current_lap,
            "fuel_in_tank_kg": fuel_in_tank_kg,
            "fuel_capacity_kg": (
                round(float(fuel.fuel_capacity_kg), 2)
                if fuel.fuel_capacity_kg is not None
                else None
            ),
            "fuel_remaining_laps": remaining_laps,
            "remaining_laps_provenance": remaining_prov,
            "remaining_laps_reason": remaining_reason,
            "derived_remaining_laps": derived_remaining_laps,
            "burn_per_lap_kg": burn_per_lap_kg,
            "burn_per_lap_provenance": (
                Provenance.DERIVED.value
                if burn_per_lap_kg is not None
                else Provenance.UNAVAILABLE.value
            ),
            "burn_source": burn_source,
            "burn_sample_laps": burn_sample_laps,
            "race_laps_remaining": race_laps_remaining,
            "margin_laps": margin_laps,
            "margin_laps_provenance": margin_prov,
            "refueling_allowed": refueling_allowed,
            "fuel_saving_needed": fuel_saving_needed,
            "pit_needed_for_fuel": pit_needed_for_fuel,
            "fuel_needed_to_finish_kg": fuel_needed_to_finish_kg,
            "units": {
                "mass": "kg",
                "burn_rate": "kg/lap",
                "range": "laps",
            },
            "telemetry": health,
        }
        return ToolResult.ok(data, data_age=health["data_age_s"])
