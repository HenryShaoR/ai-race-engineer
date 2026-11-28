"""RaceSummaryService: compact holistic race snapshot for engineer reasoning and compaction."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.ers import ErsService
from racing.app.harness.services.events import EventQueryService
from racing.app.harness.services.fuel import FuelService
from racing.app.harness.services.gap import GapService
from racing.app.harness.services.health import enrich_capabilities, telemetry_health
from racing.app.harness.services.tyres import TyreService
from racing.common.canonical import DomainName, Provenance

if TYPE_CHECKING:
    from racing.app.harness.subscriptions.service import SubscriptionService


class RaceSummaryService:
    """Composes position, fuel, tyres, conditions, strategy, events, and subscriptions."""

    def __init__(
        self,
        repo: RaceRepository,
        *,
        tyre_service: TyreService,
        fuel_service: FuelService,
        gap_service: GapService,
        event_query_service: EventQueryService,
        subscription_service: SubscriptionService,
        ers_service: ErsService | None = None,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
    ) -> None:
        self._repo = repo
        self._tyres = tyre_service
        self._fuel = fuel_service
        self._gaps = gap_service
        self._events = event_query_service
        self._subscriptions = subscription_service
        self._ers = ers_service
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)

    def get_race_summary(self) -> ToolResult:  # noqa: C901, PLR0915
        """Return a compact, provenance-aware summary of the current race state."""
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        if caps.get("session.session_type", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE:
            health = telemetry_health(self._repo, now, self._stale_threshold_s)
            return ToolResult.unavailable(
                "Session metadata is unavailable for this game",
                data_age=health["data_age_s"],
            )

        snapshots = self._repo.current_all(session.id)
        latest_ts = (
            max(snap.updated_at for snap in snapshots.values())
            if snapshots
            else session.started_at
        )
        health = telemetry_health(
            self._repo, now, self._stale_threshold_s, latest_ts
        )

        sess_snap = snapshots.get(DomainName.SESSION)
        own_snap = snapshots.get(DomainName.OWN_CAR)
        weather_snap = snapshots.get(DomainName.WEATHER)
        flags_snap = snapshots.get(DomainName.FLAGS)

        sess_state = sess_snap.state if sess_snap is not None else None
        own_car = own_snap.state if own_snap is not None else None
        weather = weather_snap.state if weather_snap is not None else None
        flags = flags_snap.state if flags_snap is not None else None

        tyre_res = self._tyres.get_tyre_status()
        fuel_res = self._fuel.get_fuel_status()
        ahead_res = self._gaps.get_gap_to(target="ahead")
        behind_res = self._gaps.get_gap_to(target="behind")
        leader_res = self._gaps.get_gap_to(target="leader")
        events_res = self._events.get_recent_events(n=5)

        if tyre_res.available and tyre_res.data is not None:
            tyre_section: dict[str, Any] = {
                "available": True,
                "compound": tyre_res.data["compound"],
                "age_laps": tyre_res.data["age_laps"],
                "wear_summary": tyre_res.data["wear_summary"],
            }
        else:
            tyre_section = {"available": False, "reason": tyre_res.reason}

        if fuel_res.available and fuel_res.data is not None:
            fuel_section: dict[str, Any] = {
                "available": True,
                "fuel_in_tank_kg": fuel_res.data["fuel_in_tank_kg"],
                "fuel_remaining_laps": fuel_res.data["fuel_remaining_laps"],
                "remaining_laps_provenance": fuel_res.data["remaining_laps_provenance"],
                "burn_per_lap_kg": fuel_res.data["burn_per_lap_kg"],
                "margin_laps": fuel_res.data["margin_laps"],
                "refueling_allowed": fuel_res.data["refueling_allowed"],
                "fuel_saving_needed": fuel_res.data["fuel_saving_needed"],
                "pit_needed_for_fuel": fuel_res.data["pit_needed_for_fuel"],
            }
            if "energy" in fuel_res.data:  # LMU: virtual energy, often the binding limit
                fuel_section["energy"] = fuel_res.data["energy"]
                fuel_section["limiting_resource"] = fuel_res.data["limiting_resource"]
        else:
            fuel_section = {"available": False, "reason": fuel_res.reason}

        if self._ers is not None:
            ers_res = self._ers.get_ers_status()
            if ers_res.available and ers_res.data is not None:
                ers_section: dict[str, Any] = {
                    "available": True,
                    "store_pct": ers_res.data.get("store_pct"),
                    "deploy_mode": ers_res.data.get("deploy_mode"),
                }
                if "overtake_available" in ers_res.data:
                    ers_section["overtake_available"] = ers_res.data["overtake_available"]
            else:
                ers_section = {"available": False, "reason": ers_res.reason}
        else:
            ers_section = {"available": False, "reason": "ERS service not configured"}

        if ahead_res.available or behind_res.available or leader_res.available:
            gaps_section: dict[str, Any] = {
                "available": True,
                "position": own_car.position if own_car is not None else None,
                "gap_to_leader_s": (
                    leader_res.data.get("gap_s")
                    if leader_res.available and leader_res.data is not None
                    else None
                ),
                "gap_ahead_s": (
                    ahead_res.data.get("gap_s")
                    if ahead_res.available and ahead_res.data is not None
                    else None
                ),
                "car_ahead": (
                    ahead_res.data.get("target")
                    if ahead_res.available and ahead_res.data is not None
                    else None
                ),
                "gap_behind_s": (
                    behind_res.data.get("gap_s")
                    if behind_res.available and behind_res.data is not None
                    else None
                ),
                "car_behind": (
                    behind_res.data.get("target")
                    if behind_res.available and behind_res.data is not None
                    else None
                ),
            }
        else:
            gaps_section = {
                "available": False,
                "position": own_car.position if own_car is not None else None,
                "reason": ahead_res.reason or "Standings telemetry unavailable",
            }

        player_pit_stops: int | None = None
        standings_snap = snapshots.get(DomainName.STANDINGS)
        if standings_snap is not None and standings_snap.state is not None:
            p_idx = standings_snap.state.player_car_index
            for entry in standings_snap.state.entries:
                if entry.car_index == p_idx:
                    player_pit_stops = entry.pit_stops
                    break

        strategy_section = {
            "in_pits": own_car.in_pits if own_car is not None else None,
            "pit_stops": player_pit_stops,
            "refueling_allowed": (
                fuel_res.data.get("refueling_allowed")
                if fuel_res.available and fuel_res.data is not None
                else None
            ),
            "fuel_saving_needed": (
                fuel_res.data.get("fuel_saving_needed")
                if fuel_res.available and fuel_res.data is not None
                else None
            ),
            "pit_needed_for_fuel": (
                fuel_res.data.get("pit_needed_for_fuel")
                if fuel_res.available and fuel_res.data is not None
                else None
            ),
            "estimated_tyre_laps_to_cliff": (
                tyre_res.data["wear_summary"].get("estimated_laps_to_cliff")
                if tyre_res.available and tyre_res.data is not None
                else None
            ),
            "wing_damage_fl_pct": own_car.wing_damage_fl_pct if own_car is not None else None,
            "wing_damage_fr_pct": own_car.wing_damage_fr_pct if own_car is not None else None,
            "mandatory_pit_done": own_car.mandatory_pit_done if own_car is not None else None,
        }

        car_settings = {
            key: getattr(own_car, key)
            for key in ("brake_bias_pct", "tc_level", "abs_level", "engine_map")
            if own_car is not None and getattr(own_car, key) is not None
        }

        summary = {
            "session": {
                "session_id": session.id,
                "game_id": session.game_id,
                "track": session.track,
                "session_type": session.session_type.value,
                "current_lap": own_car.current_lap if own_car is not None else None,
                "total_laps": sess_state.total_laps if sess_state is not None else None,
                "session_time_left_s": (
                    sess_state.session_time_left_s if sess_state is not None else None
                ),
                "last_lap_time_ms": own_car.last_lap_time_ms if own_car is not None else None,
                "best_lap_time_ms": own_car.best_lap_time_ms if own_car is not None else None,
            },
            "position_and_gaps": gaps_section,
            "tyres": tyre_section,
            "fuel": fuel_section,
            "ers": ers_section,
            "conditions": {
                "flag": flags.flag.value if flags is not None else None,
                "safety_car": flags.safety_car.value if flags is not None else None,
                "weather_condition": weather.weather_condition if weather is not None else None,
                "air_temp_c": weather.air_temp_c if weather is not None else None,
                "track_temp_c": weather.track_temp_c if weather is not None else None,
                "rain_pct": weather.rain_pct if weather is not None else None,
                "track_grip": weather.track_grip if weather is not None else None,
            },
            "car_settings": car_settings,
            "strategy": strategy_section,
            "recent_events": (
                events_res.data["events"]
                if events_res.available and events_res.data is not None
                else []
            ),
            "subscriptions": self._subscriptions.active_summary(),
            "telemetry": health,
        }
        return ToolResult.ok(summary, data_age=health["data_age_s"])
