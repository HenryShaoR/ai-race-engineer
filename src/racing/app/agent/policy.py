"""EventPolicy deciding spoken callout, proactive LLM, silent context, or drop per telemetry event."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Collection

from racing.app.agent.audio.callouts import FIXED_CALLOUT_EVENT_TYPES
from racing.common.canonical import EventRecord
from racing.common.events.catalog import EventType, is_mandatory
from racing.common.laps import lap_completed_highlights

logger = logging.getLogger("racing.app.agent.policy")


class EventAction(str, Enum):
    """Disposition chosen by EventPolicy for a single telemetry event."""

    SPEAK_FIXED = "speak_fixed"
    INJECT_AND_RESPOND = "inject_and_respond"
    INJECT_SILENT = "inject_silent"
    DROP = "drop"


@dataclass(frozen=True)
class EventDecision:
    """Result returned by EventPolicy.decide()."""

    action: EventAction
    reason: str
    also_inject_context: bool = False


DEFAULT_FIXED_CALLOUT_TYPES: frozenset[str] = FIXED_CALLOUT_EVENT_TYPES

DEFAULT_LLM_RESPOND_TYPES: frozenset[str] = frozenset(
    {
        EventType.RACE_FINISHED,
        EventType.PENALTY_ISSUED,
        EventType.PENALTY_SERVED,
        EventType.TYRE_WEAR_WARNING,
        EventType.WEATHER_CHANGE,
        EventType.DRS_STATE_CHANGED,
        EventType.LAP_COMPLETED,
        EventType.POSITION_CHANGED,
        EventType.PIT_EXIT,
    }
)

DEFAULT_SILENT_TYPES: frozenset[str] = frozenset({EventType.FLASHBACK, EventType.PIT_ENTRY})

PAIRED_CLEAR_TYPES: dict[str, frozenset[str]] = {
    EventType.GREEN_FLAG: frozenset({EventType.YELLOW_FLAG, EventType.RED_FLAG, EventType.SAFETY_CAR}),
}


class EventPolicy:
    """Applies staleness filtering, deduplication, cooldowns, and burst throttling to events."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        fixed_callout_types: Collection[str] | None = None,
        llm_respond_types: Collection[str] | None = None,
        silent_types: Collection[str] | None = None,
        dedupe_window_s: float = 10.0,
        per_type_cooldown_s: float = 6.0,
        burst_window_s: float = 8.0,
        burst_max_spoken: int = 3,
    ) -> None:
        self._clock: Callable[[], float] = clock or time.time
        self.fixed_callout_types: frozenset[str] = frozenset(
            DEFAULT_FIXED_CALLOUT_TYPES if fixed_callout_types is None else fixed_callout_types
        )
        self.llm_respond_types: frozenset[str] = frozenset(
            DEFAULT_LLM_RESPOND_TYPES if llm_respond_types is None else llm_respond_types
        )
        self.silent_types: frozenset[str] = frozenset(
            DEFAULT_SILENT_TYPES if silent_types is None else silent_types
        )
        self.dedupe_window_s = max(0.0, float(dedupe_window_s))
        self.per_type_cooldown_s = max(0.0, float(per_type_cooldown_s))
        self.burst_window_s = max(0.0, float(burst_window_s))
        self.burst_max_spoken = max(1, int(burst_max_spoken))

        self._seen_keys: dict[str, float] = {}
        self._last_spoken_by_type: dict[str, float] = {}
        self._recent_spoken: deque[float] = deque()

        self.decisions_count: int = 0
        self.dropped_expired: int = 0
        self.dropped_duplicate: int = 0
        self.dropped_throttled: int = 0
        self._race_finished_seen: bool = False
        self._last_pit_exit_ts: float | None = None
        self._last_announced_position: int | None = None

    @staticmethod
    def _dedupe_key_for(event: EventRecord) -> str:
        if event.dedupe_key:
            return f"{event.type}:{event.dedupe_key}"
        payload_key = json.dumps(event.payload, sort_keys=True, separators=(",", ":"))
        return f"{event.type}:{payload_key}"

    def _prune(self, now: float) -> None:
        if self.dedupe_window_s >= 0.0 and self._seen_keys:
            expired_keys = [
                k for k, ts in self._seen_keys.items() if (now - ts) > self.dedupe_window_s
            ]
            for k in expired_keys:
                del self._seen_keys[k]

        while self._recent_spoken and (now - self._recent_spoken[0]) > self.burst_window_s:
            self._recent_spoken.popleft()

    def _is_paired_clear(self, event_type: str) -> bool:
        paired_hazards = PAIRED_CLEAR_TYPES.get(event_type)
        if not paired_hazards:
            return False
        own_ts = self._last_spoken_by_type.get(event_type, float("-inf"))
        return any(self._last_spoken_by_type.get(h, float("-inf")) > own_ts for h in paired_hazards)

    def _clear_paired_hazards(self, event_type: str) -> None:
        paired_hazards = PAIRED_CLEAR_TYPES.get(event_type)
        if not paired_hazards:
            return
        prefixes = tuple(f"{hazard}:" for hazard in paired_hazards)
        stale_keys = [k for k in self._seen_keys if k.startswith(prefixes)]
        for k in stale_keys:
            del self._seen_keys[k]

    def decide(self, event: EventRecord, *, now_s: float | None = None) -> EventDecision:
        """Determine how the agent should handle an incoming EventRecord."""
        now = float(self._clock() if now_s is None else now_s)
        self.decisions_count += 1
        self._prune(now)

        if event.is_expired(now):
            self.dropped_expired += 1
            decision = EventDecision(EventAction.DROP, "expired")
            logger.debug(
                "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                event.type,
                event.lap,
                event.critical,
                decision.action.value,
                decision.reason,
            )
            return decision

        dkey = self._dedupe_key_for(event)
        prev_seen = self._seen_keys.get(dkey)
        if prev_seen is not None and (now - prev_seen) <= self.dedupe_window_s:
            self.dropped_duplicate += 1
            decision = EventDecision(EventAction.DROP, "duplicate")
            logger.debug(
                "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                event.type,
                event.lap,
                event.critical,
                decision.action.value,
                decision.reason,
            )
            return decision

        if event.type in self.silent_types:
            self._seen_keys[dkey] = now
            if event.type == "flashback":
                stale_prefixes = (
                    "lap_completed:",
                    "position_changed:",
                    "pit_entry:",
                    "pit_exit:",
                )
                for k in [k for k in self._seen_keys if k.startswith(stale_prefixes)]:
                    del self._seen_keys[k]
            decision = EventDecision(EventAction.INJECT_SILENT, "silent_event_type")
            logger.debug(
                "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                event.type,
                event.lap,
                event.critical,
                decision.action.value,
                decision.reason,
            )
            return decision

        if event.type in self.fixed_callout_types:
            base_action = EventAction.SPEAK_FIXED
            also_inject = False
            reason = "fixed_callout"
        elif event.type in self.llm_respond_types:
            if (
                event.type == EventType.PENALTY_ISSUED
                and event.payload.get("is_player") is False
            ):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.DROP, "non_player_penalty")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if event.type == EventType.LAP_COMPLETED and (
                self._race_finished_seen or event.payload.get("is_final_lap") is True
            ):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "final_lap_silent")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if event.type == EventType.LAP_COMPLETED and not lap_completed_highlights(event.payload):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "routine_lap")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if event.type in (EventType.PIT_ENTRY, EventType.PIT_EXIT) and self._race_finished_seen:
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "post_finish_silent")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if event.type == EventType.POSITION_CHANGED and self._race_finished_seen:
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "post_finish_silent")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if (
                event.type == EventType.POSITION_CHANGED
                and event.payload.get("after_pit_stop") is True
                and self._last_pit_exit_ts is not None
                and (now - self._last_pit_exit_ts) <= 10.0
            ):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "covered_by_pit_exit")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if (
                event.type == EventType.POSITION_CHANGED
                and event.payload.get("after_flashback") is True
            ):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "flashback_correction")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            if (
                event.type == EventType.POSITION_CHANGED
                and self._last_announced_position is not None
                and event.payload.get("new_position") == self._last_announced_position
            ):
                self._seen_keys[dkey] = now
                decision = EventDecision(EventAction.INJECT_SILENT, "position_reverted")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision
            base_action = EventAction.INJECT_AND_RESPOND
            also_inject = False
            reason = "llm_proactive"
        else:
            self._seen_keys[dkey] = now
            decision = EventDecision(EventAction.INJECT_SILENT, "unmapped_event_type")
            logger.debug(
                "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                event.type,
                event.lap,
                event.critical,
                decision.action.value,
                decision.reason,
            )
            return decision

        mandatory_or_critical = is_mandatory(event.type) or bool(event.critical)
        paired_clear = self._is_paired_clear(event.type)
        # A penalty that must be served or changes the result is never throttled (F1 can send a
        # warning and a time penalty 10 ms apart); warnings and lap invalidations still are.
        binding_penalty = event.type == EventType.PENALTY_ISSUED and event.payload.get("category") in (
            "penalty",
            "disqualification",
        )
        if not mandatory_or_critical and not paired_clear and not binding_penalty:
            last_type_ts = self._last_spoken_by_type.get(event.type)
            if (
                last_type_ts is not None
                and (now - last_type_ts) < self.per_type_cooldown_s
            ):
                self._seen_keys[dkey] = now
                self.dropped_throttled += 1
                if event.type in (EventType.LAP_COMPLETED, EventType.POSITION_CHANGED):
                    decision = EventDecision(EventAction.INJECT_SILENT, "cooldown_silent")
                else:
                    decision = EventDecision(EventAction.DROP, "cooldown")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision

            if len(self._recent_spoken) >= self.burst_max_spoken:
                self._seen_keys[dkey] = now
                self.dropped_throttled += 1
                if event.type in (EventType.LAP_COMPLETED, EventType.POSITION_CHANGED):
                    decision = EventDecision(EventAction.INJECT_SILENT, "burst_silent")
                else:
                    decision = EventDecision(EventAction.DROP, "burst_throttled")
                logger.debug(
                    "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
                    event.type,
                    event.lap,
                    event.critical,
                    decision.action.value,
                    decision.reason,
                )
                return decision

        self._seen_keys[dkey] = now
        self._last_spoken_by_type[event.type] = now
        self._recent_spoken.append(now)
        self._clear_paired_hazards(event.type)
        if event.type == "race_finished":
            self._race_finished_seen = True
        if event.type == "pit_exit":
            self._last_pit_exit_ts = now
            if event.payload.get("position") is not None:
                self._last_announced_position = int(event.payload["position"])
        if event.type == EventType.POSITION_CHANGED and event.payload.get("new_position") is not None:
            self._last_announced_position = int(event.payload["new_position"])
        decision = EventDecision(base_action, reason, also_inject_context=also_inject)
        logger.debug(
            "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s, also_inject=%s)",
            event.type,
            event.lap,
            event.critical,
            decision.action.value,
            decision.reason,
            decision.also_inject_context,
        )
        return decision

    def reset(self) -> None:
        """Clear dedup, cooldown, and burst windows and reset counters."""
        self._seen_keys.clear()
        self._last_spoken_by_type.clear()
        self._recent_spoken.clear()
        self.decisions_count = 0
        self.dropped_expired = 0
        self.dropped_duplicate = 0
        self.dropped_throttled = 0
        self._race_finished_seen = False
        self._last_pit_exit_ts = None
        self._last_announced_position = None
