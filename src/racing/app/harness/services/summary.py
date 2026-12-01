"""RaceSummaryService: compact holistic race snapshot for engineer reasoning and compaction."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.ers import ErsService
from racing.app.harness.services.events import EventQueryService
from racing.app.harness.services.fuel import FuelService, FuelStatus
from racing.app.harness.services.gap import GapService
from racing.app.harness.services.health import enrich_capabilities, telemetry_health
from racing.app.harness.services.tyres import TyreService, TyreStatus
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

    def get_race_summary(self) -> ToolResult:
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

        tyres = self._tyres.tyre_status()
        fuel = self._fuel.fuel_status()
        gaps_section = self._gaps_section(own_car)
        events_res = self._events.get_recent_events(n=5)
        standings_snap = snapshots.get(DomainName.STANDINGS)

        strategy_section = {
            "in_pits": own_car.in_pits if own_car is not None else None,
            "pit_stops": _player_pit_stops(standings_snap.state if standings_snap is not None else None),
            "refueling_allowed": None if isinstance(fuel, ToolResult) else fuel.refueling_allowed,
            "fuel_saving_needed": None if isinstance(fuel, ToolResult) else fuel.finish.fuel_saving_needed,
            "pit_needed_for_fuel": None if isinstance(fuel, ToolResult) else fuel.finish.pit_needed_for_fuel,
            "estimated_tyre_laps_to_cliff": None if isinstance(tyres, ToolResult) else tyres.laps_to_cliff,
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
            "tyres": _tyre_section(tyres),
            "fuel": _fuel_section(fuel),
            "ers": self._ers_section(),
            "conditions": {
                "flag": flags.flag.value if flags is not None else None,
                "safety_car": flags.safety_car.value if flags is not None else None,
                "weather_condition": weather.weather_condition if weather is not None else None,
                "air_temp_c": weather.air_temp_c if weather is not None else None,
                "track_temp_c": weather.track_temp_c if weather is not None else None,
                "rain_pct": weather.rain_pct if weather is not None else None,
                "rain_chance_pct": weather.rain_chance_pct if weather is not None else None,
                "track_grip": weather.track_grip if weather is not None else None,
            },
            "car_settings": car_settings,
            "strategy": strategy_section,
            "recent_events": events["events"] if (events := _data(events_res)) is not None else [],
            "subscriptions": self._subscriptions.active_summary(),
            "telemetry": health,
        }
        return ToolResult.ok(summary, data_age=health["data_age_s"])

    def _ers_section(self) -> dict[str, Any]:
        if self._ers is None:
            return {"available": False, "reason": "ERS service not configured"}
        res = self._ers.get_ers_status()
        data = _data(res)
        if data is None:
            return {"available": False, "reason": res.reason}
        section: dict[str, Any] = {
            "available": True,
            "store_pct": data.get("store_pct"),
            "deploy_mode": data.get("deploy_mode"),
        }
        if "overtake_available" in data:
            section["overtake_available"] = data["overtake_available"]
        return section

    def _gaps_section(self, own_car: Any) -> dict[str, Any]:
        position = own_car.position if own_car is not None else None
        ahead_res = self._gaps.get_gap_to(target="ahead")
        behind_res = self._gaps.get_gap_to(target="behind")
        leader_res = self._gaps.get_gap_to(target="leader")
        if not (ahead_res.available or behind_res.available or leader_res.available):
            return {
                "available": False,
                "position": position,
                "reason": ahead_res.reason or "Standings telemetry unavailable",
            }
        ahead, behind, leader = _data(ahead_res), _data(behind_res), _data(leader_res)
        return {
            "available": True,
            "position": position,
            "gap_to_leader_s": leader.get("gap_s") if leader is not None else None,
            "gap_ahead_s": ahead.get("gap_s") if ahead is not None else None,
            "car_ahead": ahead.get("target") if ahead is not None else None,
            "gap_behind_s": behind.get("gap_s") if behind is not None else None,
            "car_behind": behind.get("target") if behind is not None else None,
        }


def _data(res: ToolResult) -> dict[str, Any] | None:
    """A tool result's data when it is available."""
    return res.data if res.available and res.data is not None else None


def _tyre_section(tyres: TyreStatus | ToolResult) -> dict[str, Any]:
    if isinstance(tyres, ToolResult):
        return {"available": False, "reason": tyres.reason}
    return {
        "available": True,
        "compound": tyres.compound,
        "age_laps": tyres.age_laps,
        "wear_summary": tyres.wear_summary,
    }


def _fuel_section(fuel: FuelStatus | ToolResult) -> dict[str, Any]:
    if isinstance(fuel, ToolResult):
        return {"available": False, "reason": fuel.reason}
    section: dict[str, Any] = {
        "available": True,
        "fuel_in_tank_kg": fuel.fuel_in_tank_kg,
        "fuel_remaining_laps": fuel.fuel_remaining_laps,
        "remaining_laps_provenance": fuel.remaining_laps_provenance,
        "burn_per_lap_kg": fuel.burn_per_lap_kg,
        "margin_laps": fuel.finish.margin_laps,
        "refueling_allowed": fuel.refueling_allowed,
        "fuel_saving_needed": fuel.finish.fuel_saving_needed,
        "pit_needed_for_fuel": fuel.finish.pit_needed_for_fuel,
    }
    if fuel.energy is not None:  # LMU: virtual energy, often the binding limit
        section["energy"] = fuel.energy
        section["limiting_resource"] = fuel.limiting_resource
    return section


def _player_pit_stops(standings: Any) -> int | None:
    if standings is None:
        return None
    entry = next((e for e in standings.entries if e.car_index == standings.player_car_index), None)
    return entry.pit_stops if entry is not None else None
