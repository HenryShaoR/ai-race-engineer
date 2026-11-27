"""Lap completion detection rule emitting lap_completed events."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.common.event_types import EVENT_CATALOG
from racing.common.laps import build_lap_entry
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.sinks.laps import extract_completed_lap


class LapRule(EventRule):
    """Emits a lap_completed event whenever the player finishes a lap."""

    def __init__(self) -> None:
        self._laps: list[dict[str, Any]] = []

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed:
            self._laps.clear()
        if ctx.rewound and ctx.rewind_to_game_time_s is not None:
            self._laps = [
                entry
                for entry in self._laps
                if entry["completed_game_time_s"] is not None
                and entry["completed_game_time_s"] <= ctx.rewind_to_game_time_s
            ]

        if not ctx.lap_changed or ctx.completed_lap_number is None:
            return []

        raw = extract_completed_lap(frame, ctx)
        lap_number = int(raw["lap_number"])
        lap_time_ms = raw["lap_time_ms"]
        is_valid = bool(raw["is_valid"])

        prior = [entry for entry in self._laps if entry["lap_number"] != lap_number]
        prev_lap_time_ms = (
            prior[-1]["lap_time_ms"]
            if (prior and prior[-1]["lap_time_ms"] is not None and prior[-1]["lap_time_ms"] > 0)
            else None
        )
        prior_valid_times = [
            entry["lap_time_ms"]
            for entry in prior
            if entry["is_valid"] and entry["lap_time_ms"] is not None and entry["lap_time_ms"] > 0
        ]
        prior_best_valid_ms = min(prior_valid_times) if prior_valid_times else None

        is_personal_best = bool(
            is_valid
            and lap_time_ms is not None
            and lap_time_ms > 0
            and (prior_best_valid_ms is None or lap_time_ms < prior_best_valid_ms)
        )
        best_valid_ms = lap_time_ms if is_personal_best else prior_best_valid_ms

        self._laps = prior + [
            {
                "lap_number": lap_number,
                "lap_time_ms": lap_time_ms,
                "is_valid": is_valid,
                "completed_game_time_s": frame.game_time_s,
            }
        ]

        payload = build_lap_entry(
            lap_number=lap_number,
            lap_time_ms=lap_time_ms,
            sector1_ms=raw["sector1_ms"],
            sector2_ms=raw["sector2_ms"],
            sector3_ms=raw["sector3_ms"],
            is_valid=is_valid,
            compound=raw["compound"],
            position_start=raw["position_start"],
            position_end=raw["position_end"],
            fuel_start_kg=raw["fuel_start_kg"],
            fuel_end_kg=raw["fuel_end_kg"],
            best_valid_lap_time_ms=best_valid_ms,
            prev_lap_time_ms=prev_lap_time_ms,
            is_personal_best=is_personal_best,
        )
        if ctx.is_final_lap:
            payload["is_final_lap"] = True

        spec = EVENT_CATALOG["lap_completed"]
        return [
            EmittedEvent(
                event_type="lap_completed",
                priority=spec.priority,
                lap=lap_number,
                created_at=frame.timestamp_s,
                valid_until=(
                    frame.timestamp_s + spec.default_ttl_s
                    if spec.default_ttl_s is not None
                    else None
                ),
                dedupe_key=f"lap_completed:{lap_number}",
                payload=payload,
            )
        ]
