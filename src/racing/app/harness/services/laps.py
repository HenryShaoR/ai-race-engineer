"""LapService: completed player lap times, sector breakdown, deltas, and positions."""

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
from racing.common.canonical import Provenance
from racing.common.laps import build_lap_entry, format_lap_time_ms


class LapService:
    """Queries recorded completed player laps and enriches them with deltas and formatting."""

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

    def get_lap_times(self, *, last_n: int | None = None) -> ToolResult:
        """Return all completed player laps (or the most recent last_n) for the active session."""
        if last_n is not None and (
            isinstance(last_n, bool) or not isinstance(last_n, int) or last_n <= 0
        ):
            raise ValueError("last_n must be a positive integer")

        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")

        now = self._clock()
        latest_ts = latest_telemetry_timestamp(self._repo, session)
        health = telemetry_health(self._repo, now, self._stale_threshold_s, latest_ts)

        all_laps = self._repo.laps(n=None, session_id=session.id)
        validity_known = (
            enrich_capabilities(session.capabilities).get(
                "own_car.current_lap_invalid", Provenance.NATIVE
            )
            != Provenance.UNAVAILABLE
        )

        best_valid_ms: int | None = None
        best_lap_number: int | None = None
        valid_laps = 0
        for lap in all_laps:
            if lap.is_valid:
                valid_laps += 1
                if (
                    lap.lap_time_ms is not None
                    and lap.lap_time_ms > 0
                    and (best_valid_ms is None or lap.lap_time_ms < best_valid_ms)
                ):
                    best_valid_ms = lap.lap_time_ms
                    best_lap_number = lap.lap_number

        entries: list[dict[str, Any]] = []
        prev_lap_time_ms: int | None = None
        for lap in all_laps:
            is_pb = bool(
                lap.is_valid
                and best_valid_ms is not None
                and lap.lap_time_ms == best_valid_ms
                and lap.lap_number == best_lap_number
            )
            entries.append(
                build_lap_entry(
                    lap_number=lap.lap_number,
                    lap_time_ms=lap.lap_time_ms,
                    sector1_ms=lap.sector1_ms,
                    sector2_ms=lap.sector2_ms,
                    sector3_ms=lap.sector3_ms,
                    is_valid=lap.is_valid,
                    compound=lap.compound,
                    position_start=lap.position_start,
                    position_end=lap.position_end,
                    fuel_start_kg=lap.fuel_start_kg,
                    fuel_end_kg=lap.fuel_end_kg,
                    best_valid_lap_time_ms=best_valid_ms,
                    prev_lap_time_ms=prev_lap_time_ms,
                    is_personal_best=is_pb,
                    validity_known=validity_known,
                )
            )
            prev_lap_time_ms = (
                lap.lap_time_ms
                if lap.lap_time_ms is not None and lap.lap_time_ms > 0
                else None
            )

        if last_n is not None:
            entries = entries[-last_n:]

        return ToolResult.ok(
            {
                "session_id": session.id,
                "completed_laps": len(all_laps),
                "valid_laps": valid_laps if validity_known else None,
                "best_lap_number": best_lap_number,
                "best_lap_time_ms": best_valid_ms,
                "best_lap_time": format_lap_time_ms(best_valid_ms),
                "laps": entries,
                "telemetry": health,
            },
            data_age=health["data_age_s"],
        )
