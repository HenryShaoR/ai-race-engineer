"""Capability enrichment, telemetry staleness health, and capability reporting service."""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Sequence

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository, SessionRecord
from racing.common.canonical import Provenance
from racing.common.events.catalog import filter_supported_events


def latest_telemetry_timestamp(
    repo: RaceRepository,
    session: SessionRecord | None = None,
) -> float | None:
    """Return the latest domain snapshot timestamp, falling back to heartbeat or session start."""
    resolved_session = session if session is not None else repo.active_session()
    session_id = resolved_session.id if resolved_session is not None else None
    snapshots = repo.current_all(session_id)
    if snapshots:
        return max(snap.updated_at for snap in snapshots.values())
    hb = repo.heartbeat()
    if hb is not None:
        return hb.updated_at
    if resolved_session is not None:
        return resolved_session.started_at
    return None


def enrich_capabilities(raw_caps: Mapping[str, Provenance]) -> dict[str, Provenance]:
    """Augment native field capabilities with fields derived by harness services."""
    caps = dict(raw_caps)
    if (
        caps.get("fuel.fuel_in_tank_kg", Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE
        and caps.get("fuel.fuel_remaining_laps", Provenance.UNAVAILABLE) == Provenance.UNAVAILABLE
    ):
        caps["fuel.fuel_remaining_laps"] = Provenance.DERIVED
    return caps


def telemetry_health(
    repo: RaceRepository,
    now: float,
    stale_threshold_s: float = 5.0,
    domain_updated_at: float | None = None,
) -> dict[str, Any]:
    """Compute data age, sampler heartbeat age, and overall staleness."""
    data_age_s = (
        round(max(0.0, now - domain_updated_at), 3)
        if domain_updated_at is not None
        else None
    )
    hb = repo.heartbeat()
    heartbeat_age_s = (
        round(max(0.0, now - hb.updated_at), 3)
        if hb is not None
        else None
    )
    heartbeat_status = hb.status if hb is not None else "missing"
    stale = bool(
        (data_age_s is not None and data_age_s > stale_threshold_s)
        or (heartbeat_age_s is not None and heartbeat_age_s > stale_threshold_s)
        or (hb is not None and hb.status != "running")
    )
    return {
        "data_age_s": data_age_s,
        "heartbeat_status": heartbeat_status,
        "heartbeat_age_s": heartbeat_age_s,
        "telemetry_stale": stale,
    }


class CapabilityService:
    """Reports session telemetry capabilities, derived metrics, and supported events/tools."""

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

    def effective_capabilities(self, session_id: int | None = None) -> dict[str, Provenance]:
        """Return effective field capabilities (native + derived) for the session."""
        raw_caps = self._repo.capabilities(session_id=session_id)
        if not raw_caps:
            return {}
        return enrich_capabilities(raw_caps)

    def get_capabilities_report(self, available_tool_names: Sequence[str]) -> ToolResult:
        """Build a grouped capability, event, and tool report for the active session."""
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        snapshots = self._repo.current_all(session.id)
        latest_updated = (
            max(snap.updated_at for snap in snapshots.values())
            if snapshots
            else session.started_at
        )
        health = telemetry_health(
            self._repo,
            now,
            stale_threshold_s=self._stale_threshold_s,
            domain_updated_at=latest_updated,
        )

        grouped: dict[str, dict[str, list[str]]] = {
            "native": {},
            "derived": {},
            "unavailable": {},
        }
        for field_path, prov in sorted(caps.items()):
            domain = field_path.split(".")[0]
            grouped[prov.value].setdefault(domain, []).append(field_path)

        supported_events = [
            spec.event_type for spec in filter_supported_events(caps)
        ]

        return ToolResult.ok(
            {
                "session_id": session.id,
                "game_id": session.game_id,
                "track_name": session.track,
                "session_type": session.session_type.value,
                "available_tools": list(available_tool_names),
                "supported_event_types": supported_events,
                "fields": grouped,
                "counts": {
                    "native": sum(len(v) for v in grouped["native"].values()),
                    "derived": sum(len(v) for v in grouped["derived"].values()),
                    "unavailable": sum(len(v) for v in grouped["unavailable"].values()),
                },
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )
