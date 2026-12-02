"""EventPolicy deciding spoken callout, proactive LLM, silent context, or drop per telemetry event."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import StrEnum

from racing.app.agent.audio.callouts import FIXED_CALLOUT_EVENT_TYPES
from racing.app.harness import EventRecord
from racing.common.events.catalog import (
    CLEARED_BY,
    OPTIONAL_EVENT_TYPES,
    EventType,
    Response,
    is_mandatory,
    types_with,
)
from racing.common.events.penalties import penalty_category
from racing.common.laps import lap_completed_highlights

logger = logging.getLogger("racing.app.agent.policy")


class EventAction(StrEnum):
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


DEFAULT_FIXED_CALLOUT_TYPES: frozenset[str] = FIXED_CALLOUT_EVENT_TYPES

DEFAULT_LLM_RESPOND_TYPES: frozenset[str] = types_with(Response.LLM)
DEFAULT_SILENT_TYPES: frozenset[str] = types_with(Response.SILENT)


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

    @property
    def race_finished_seen(self) -> bool:
        """Whether the chequered flag was announced this session (later pit and position events stay silent)."""
        return self._race_finished_seen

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
        paired_hazards = CLEARED_BY.get(event_type)
        if not paired_hazards:
            return False
        own_ts = self._last_spoken_by_type.get(event_type, float("-inf"))
        return any(self._last_spoken_by_type.get(h, float("-inf")) > own_ts for h in paired_hazards)

    def _clear_paired_hazards(self, event_type: str) -> None:
        paired_hazards = CLEARED_BY.get(event_type)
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
        decision = self._decide(event, now)
        logger.debug(
            "EventPolicy.decide(%s, lap=%s, critical=%s) -> %s (%s)",
            event.type, event.lap, event.critical, decision.action.value, decision.reason,
        )
        return decision

    # Events these types announce make a position change in the same window redundant.
    pit_exit_covers_position_s = 10.0
    # The meatball callout already tells the driver about the damage that brought it out.
    meatball_covers_damage_s = 10.0
    # Types that stay in the conversation, unspoken, when throttled (they carry context).

    def _decide(self, event: EventRecord, now: float) -> EventDecision:
        if event.is_expired(now):
            self.dropped_expired += 1
            return EventDecision(EventAction.DROP, "expired")
        key = self._dedupe_key_for(event)
        prev_seen = self._seen_keys.get(key)
        if prev_seen is not None and (now - prev_seen) <= self.dedupe_window_s:
            self.dropped_duplicate += 1
            return EventDecision(EventAction.DROP, "duplicate")
        self._seen_keys[key] = now

        if event.type in self.silent_types:
            if event.type == EventType.FLASHBACK:
                self._forget_after_flashback()
            return EventDecision(EventAction.INJECT_SILENT, "silent_event_type")
        if self._covered_by_meatball(event, now):
            return EventDecision(EventAction.INJECT_SILENT, "covered_by_meatball")
        if event.type in self.fixed_callout_types:
            action, reason = EventAction.SPEAK_FIXED, "fixed_callout"
        elif event.type in self.llm_respond_types:
            quiet = self._quiet(event, now)
            if quiet is not None:
                return quiet
            action, reason = EventAction.INJECT_AND_RESPOND, "llm_proactive"
        else:
            return EventDecision(EventAction.INJECT_SILENT, "unmapped_event_type")

        throttled = self._throttled(event, now)
        if throttled is not None:
            return throttled
        self._spoken(event, now)
        return EventDecision(action, reason)

    def _covered_by_meatball(self, event: EventRecord, now: float) -> bool:
        """Damage just after the meatball was spoken: the meatball already told the driver."""
        if event.type != EventType.CAR_DAMAGE:
            return False
        meatball = self._last_spoken_by_type.get(EventType.ORANGE_FLAG)
        return meatball is not None and now - meatball <= self.meatball_covers_damage_s

    def _forget_after_flashback(self) -> None:
        """The race went back in time: lap, position and pit events may come again."""
        stale = ("lap_completed:", "position_changed:", "pit_entry:", "pit_exit:")
        for k in [k for k in self._seen_keys if k.startswith(stale)]:
            del self._seen_keys[k]

    def _quiet(self, event: EventRecord, now: float) -> EventDecision | None:
        """Why an LLM-response event should not be spoken now (None: speak it)."""
        kind, payload = event.type, event.payload
        if kind == EventType.PENALTY_ISSUED and payload.get("is_player") is False:
            return EventDecision(EventAction.DROP, "non_player_penalty")
        silent: str | None = None
        if kind == EventType.LAP_COMPLETED:
            if self._race_finished_seen or payload.get("is_final_lap") is True:
                silent = "final_lap_silent"
            elif not lap_completed_highlights(payload):
                silent = "routine_lap"
        elif kind in (EventType.PIT_ENTRY, EventType.PIT_EXIT) and self._race_finished_seen:
            silent = "post_finish_silent"
        elif kind == EventType.POSITION_CHANGED:
            if self._race_finished_seen:
                silent = "post_finish_silent"
            elif (
                payload.get("after_pit_stop") is True
                and self._last_pit_exit_ts is not None
                and (now - self._last_pit_exit_ts) <= self.pit_exit_covers_position_s
            ):
                silent = "covered_by_pit_exit"
            elif payload.get("after_flashback") is True:
                silent = "flashback_correction"
            elif self._last_announced_position is not None and payload.get("new_position") == self._last_announced_position:
                silent = "position_reverted"
        return EventDecision(EventAction.INJECT_SILENT, silent) if silent else None

    def _throttled(self, event: EventRecord, now: float) -> EventDecision | None:
        """Per-type cooldown and burst limit, except for events that must always be heard."""
        # A penalty that must be served or changes the result is never throttled (F1 can send a
        # warning and a time penalty 10 ms apart); warnings and lap invalidations still are.
        category = penalty_category(event.payload.get("category"))
        binding_penalty = event.type == EventType.PENALTY_ISSUED and category is not None and category.is_binding
        if is_mandatory(event.type) or event.critical or self._is_paired_clear(event.type) or binding_penalty:
            return None
        last = self._last_spoken_by_type.get(event.type)
        if last is not None and (now - last) < self.per_type_cooldown_s:
            reason = "cooldown"
        elif len(self._recent_spoken) >= self.burst_max_spoken:
            reason = "burst"
        else:
            return None
        self.dropped_throttled += 1
        if event.type in OPTIONAL_EVENT_TYPES:
            return EventDecision(EventAction.INJECT_SILENT, f"{reason}_silent")
        return EventDecision(EventAction.DROP, "cooldown" if reason == "cooldown" else "burst_throttled")

    def _spoken(self, event: EventRecord, now: float) -> None:
        self._last_spoken_by_type[event.type] = now
        self._recent_spoken.append(now)
        self._clear_paired_hazards(event.type)
        if event.type == EventType.RACE_FINISHED:
            self._race_finished_seen = True
        if event.type == EventType.PIT_EXIT:
            self._last_pit_exit_ts = now
            if event.payload.get("position") is not None:
                self._last_announced_position = int(event.payload["position"])
        if event.type == EventType.POSITION_CHANGED and event.payload.get("new_position") is not None:
            self._last_announced_position = int(event.payload["new_position"])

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
