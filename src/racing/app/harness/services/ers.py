"""ErsService: player ERS battery state, deploy mode, per-lap harvest/deploy, and overtake status."""

from __future__ import annotations

import time
from typing import Any, Callable

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository
from racing.app.harness.services.capabilities import (
    enrich_capabilities,
    latest_telemetry_timestamp,
    telemetry_health,
)
from racing.common.canonical import DomainName, Provenance


def _j_to_mj(joules: float | None) -> float | None:
    if joules is None:
        return None
    return round(float(joules) / 1_000_000.0, 3)


def _clamp_pct(ratio: float) -> float:
    return round(max(0.0, min(100.0, ratio * 100.0)), 1)


class ErsService:
    """Computes player ERS battery, deploy allowance, harvested energy, and overtake status."""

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

    def get_ers_status(self) -> ToolResult:
        """Return player ERS state of charge, deploy mode, and lap harvest/deploy breakdown."""
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        latest_ts = latest_telemetry_timestamp(self._repo, session)
        health = telemetry_health(self._repo, now, self._stale_threshold_s, latest_ts)

        if caps.get("own_car.ers_store_energy_j", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE:
            return ToolResult.unavailable(
                "Game does not expose ERS telemetry",
                data_age=health["data_age_s"],
            )

        own_snap = self._repo.current(DomainName.OWN_CAR, session.id)
        if own_snap is None or own_snap.state is None:
            return ToolResult.unavailable(
                "Own car telemetry not yet received",
                data_age=health["data_age_s"],
            )

        own = own_snap.state
        store_j = own.ers_store_energy_j
        max_store_j = own.ers_max_store_energy_j
        store_pct = (
            _clamp_pct(store_j / max_store_j)
            if (store_j is not None and max_store_j is not None and max_store_j > 0.0)
            else None
        )

        deployed_j = own.ers_deployed_this_lap_j
        max_deploy_j = own.ers_max_deploy_per_lap_j
        deploy_rem_mj = (
            round(max(0.0, (max_deploy_j - deployed_j) / 1_000_000.0), 3)
            if (max_deploy_j is not None and deployed_j is not None)
            else None
        )
        deploy_rem_pct = (
            _clamp_pct((max_deploy_j - deployed_j) / max_deploy_j)
            if (max_deploy_j is not None and max_deploy_j > 0.0 and deployed_j is not None)
            else None
        )

        mguk_j = own.ers_harvested_mguk_j
        mguh_j = own.ers_harvested_mguh_j
        if mguk_j is not None and mguh_j is not None:
            harvested_total_mj: float | None = round((mguk_j + mguh_j) / 1_000_000.0, 3)
        elif mguk_j is not None:
            harvested_total_mj = _j_to_mj(mguk_j)
        elif mguh_j is not None:
            harvested_total_mj = _j_to_mj(mguh_j)
        else:
            harvested_total_mj = None

        data: dict[str, Any] = {
            "session_id": session.id,
            "lap": own.current_lap,
            "store_pct": store_pct,
            "store_energy_mj": _j_to_mj(store_j),
            "max_store_energy_mj": _j_to_mj(max_store_j),
            "deploy_mode": own.ers_deploy_mode,
            "deployed_this_lap_mj": _j_to_mj(deployed_j),
            "max_deploy_per_lap_mj": _j_to_mj(max_deploy_j),
            "deploy_remaining_this_lap_mj": deploy_rem_mj,
            "deploy_remaining_this_lap_pct": deploy_rem_pct,
            "harvested_mguk_mj": _j_to_mj(mguk_j),
            "harvested_mguh_mj": _j_to_mj(mguh_j),
            "harvested_total_mj": harvested_total_mj,
        }

        if own.ers_harvest_limit_per_lap_j is not None:
            limit_mj = _j_to_mj(own.ers_harvest_limit_per_lap_j)
            data["harvest_limit_per_lap_mj"] = limit_mj
            if limit_mj is not None and harvested_total_mj is not None:
                data["harvest_remaining_this_lap_mj"] = round(
                    max(0.0, limit_mj - harvested_total_mj), 3
                )
        if own.overtake_available is not None:
            data["overtake_available"] = bool(own.overtake_available)
        if own.overtake_active is not None:
            data["overtake_active"] = bool(own.overtake_active)

        data["telemetry"] = health
        return ToolResult.ok(data, data_age=health["data_age_s"])
