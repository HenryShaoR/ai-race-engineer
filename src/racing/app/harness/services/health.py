"""Telemetry freshness and effective capabilities, shared by the harness services."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.repositories.base import RaceRepository, SessionRecord
from racing.common.canonical import Provenance
from racing.common.db import SamplerStatus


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
        or (hb is not None and hb.status is not SamplerStatus.RUNNING)
    )
    return {
        "data_age_s": data_age_s,
        "heartbeat_status": heartbeat_status,
        "heartbeat_age_s": heartbeat_age_s,
        "telemetry_stale": stale,
    }
