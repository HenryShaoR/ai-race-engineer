"""Capability enrichment, telemetry staleness health, and capability reporting service."""

from __future__ import annotations

from collections.abc import Sequence

from racing.app.harness.records import ToolResult
from racing.app.harness.services.base import TelemetryService
from racing.app.harness.services.health import enrich_capabilities, telemetry_health
from racing.common.canonical import Provenance
from racing.common.events.catalog import filter_supported_events


class CapabilityService(TelemetryService):
    """Reports session telemetry capabilities, derived metrics, and supported events/tools."""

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
