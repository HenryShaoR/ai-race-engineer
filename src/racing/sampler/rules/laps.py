"""Lap completion detection rule emitting lap_completed events."""

from __future__ import annotations

from typing import Any, NamedTuple

from racing.common.canonical import CanonicalFrame, NativeCode, Provenance
from racing.common.events.catalog import EventType
from racing.common.laps import build_lap_entry
from racing.common.units import MS_PER_S
from racing.sampler.completed_lap import extract_completed_lap
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


class _FastestLap(NamedTuple):
    """The session's fastest lap as it stood from ``game_time_s`` on."""

    game_time_s: float | None
    lap_ms: int


class LapRule(EventRule):
    """Emits a lap_completed event whenever the player finishes a lap."""

    def __init__(self) -> None:
        self._laps: list[dict[str, Any]] = []
        self._fastest_history: list[_FastestLap] = []
        self._saw_other_car_lap: bool = False
        self._pending_player_ftlp_ms: int | None = None
        self._pending_player_ftlp_ts: float | None = None

    def _current_session_fastest_ms(self) -> int | None:
        return self._fastest_history[-1].lap_ms if self._fastest_history else None

    def _record_session_fastest(self, lap_ms: int | None, game_time_s: float | None) -> None:
        if lap_ms is None or lap_ms <= 0:
            return
        curr = self._current_session_fastest_ms()
        if curr is None or lap_ms < curr:
            self._fastest_history.append(_FastestLap(game_time_s, int(lap_ms)))

    def reset(self) -> None:
        self._laps.clear()
        self._fastest_history.clear()
        self._saw_other_car_lap = False
        self._pending_player_ftlp_ms = None
        self._pending_player_ftlp_ts = None

    def on_rewind(self, to_game_time_s: float | None) -> None:
        """Keep the laps (and session-best history) completed before the rewind target."""
        if to_game_time_s is None:
            return
        self._laps = [
            entry for entry in self._laps
            if entry["completed_game_time_s"] is not None and entry["completed_game_time_s"] <= to_game_time_s
        ]
        self._fastest_history = [
            f for f in self._fastest_history if f.game_time_s is not None and f.game_time_s <= to_game_time_s
        ]
        self._pending_player_ftlp_ms = None
        self._pending_player_ftlp_ts = None

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        self._observe_fastest_lap_events(frame)
        self._observe_other_cars(frame)
        if not ctx.lap_changed or ctx.completed_lap_number is None:
            return []

        raw = extract_completed_lap(frame, ctx)
        lap_number = int(raw["lap_number"])
        lap_time_ms = raw["lap_time_ms"]
        is_valid = bool(raw["is_valid"])
        timed = is_valid and lap_time_ms is not None and lap_time_ms > 0

        prior = [entry for entry in self._laps if entry["lap_number"] != lap_number]
        prev_lap_time_ms = _positive(prior[-1]["lap_time_ms"]) if prior else None
        prior_valid_times = [e["lap_time_ms"] for e in prior if e["is_valid"] and _positive(e["lap_time_ms"])]
        prior_best_valid_ms = min(prior_valid_times) if prior_valid_times else None
        is_personal_best = bool(timed and (prior_best_valid_ms is None or lap_time_ms < prior_best_valid_ms))
        best_valid_ms = lap_time_ms if is_personal_best else prior_best_valid_ms
        is_session_fastest = bool(
            timed and prev_lap_time_ms is not None and self._fastest_in_session(frame, lap_time_ms)
        )
        self._pending_player_ftlp_ms = None
        self._pending_player_ftlp_ts = None
        if timed:
            self._record_session_fastest(lap_time_ms, frame.game_time_s)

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
            validity_known=frame.provenance.get("own_car.current_lap_invalid", Provenance.NATIVE)
            != Provenance.UNAVAILABLE,
            is_session_fastest=is_session_fastest,
        )
        if ctx.is_final_lap:
            payload["is_final_lap"] = True

        return [
            EmittedEvent.from_catalog(
                event_type=EventType.LAP_COMPLETED,
                lap=lap_number,
                created_at=frame.timestamp_s,
                dedupe_key=f"lap_completed:{lap_number}",
                payload=payload,
            )
        ]

    def _observe_fastest_lap_events(self, frame: CanonicalFrame) -> None:
        """The game's own fastest-lap events: the player's waits for the lap, others' set the field best."""
        for ev in frame.native_events:
            if ev.code != NativeCode.FASTEST_LAP:
                continue
            raw_s = ev.payload.get("lap_time_s")
            if not isinstance(raw_s, (int, float)) or raw_s <= 0:
                continue
            ftlp_ms = int(round(float(raw_s) * MS_PER_S))
            if ev.payload.get("is_player") is True:
                self._pending_player_ftlp_ms = ftlp_ms
                self._pending_player_ftlp_ts = frame.timestamp_s
            else:
                self._saw_other_car_lap = True
                self._record_session_fastest(ftlp_ms, frame.game_time_s)

    def _observe_other_cars(self, frame: CanonicalFrame) -> None:
        if frame.standings is None:
            return
        p_idx = frame.standings.player_car_index
        for entry in frame.standings.entries:
            if p_idx is not None and entry.car_index == p_idx:
                continue
            for t_ms in (entry.best_lap_ms, entry.last_lap_ms):
                if t_ms is not None and t_ms > 0:
                    self._saw_other_car_lap = True
                    self._record_session_fastest(t_ms, frame.game_time_s)

    def _fastest_in_session(self, frame: CanonicalFrame, lap_time_ms: int) -> bool:
        """The game flagged this lap as the fastest, or it beats every lap other cars have set."""
        ftlp_matched = (
            self._pending_player_ftlp_ms is not None
            and self._pending_player_ftlp_ts is not None
            and (frame.timestamp_s - self._pending_player_ftlp_ts) <= 2.0
            and abs(lap_time_ms - self._pending_player_ftlp_ms) <= 50
        )
        field_best = self._current_session_fastest_ms()
        beats_field = self._saw_other_car_lap and (field_best is None or lap_time_ms < field_best)
        return ftlp_matched or beats_field


def _positive(ms: int | None) -> int | None:
    return ms if (ms is not None and ms > 0) else None
