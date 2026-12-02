"""Shared event prompt formatting, silence detection, and race context snapshot helpers."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from typing import Any

from racing.app.agent.voice.base import Turn, TurnSource
from racing.app.harness import EventRecord, Harness
from racing.common.canonical import NativeCode
from racing.common.events.catalog import OPTIONAL_EVENT_TYPES, EventType
from racing.common.events.penalties import PenaltyCategory, PenaltyKind, penalty_category
from racing.common.games import is_refueling_allowed
from racing.common.laps import lap_completed_highlights
from racing.common.race_math import laps_after_current
from racing.common.units import ms_to_s

_SILENCE_MARKERS = frozenset({"", "silent", "silence", "no response", "none"})
_TAG_RE = re.compile(r"<[^>]+>")


def is_track_limits_warning(event: EventRecord) -> bool:
    """A counted track-limits cut that is only a warning (LMU penalty points, AMS2 black-and-white)."""
    return (
        event.type == EventType.PENALTY_ISSUED
        and event.payload.get("category") == PenaltyCategory.WARNING
        and "track_limits" in str(event.payload.get("infringement") or "")
    )


def is_optional_event(event: EventRecord) -> bool:
    """Events the model may answer with silence: routine laps, position changes, track-limit reminders."""
    return event.type in OPTIONAL_EVENT_TYPES or is_track_limits_warning(event)


def event_turn(event: EventRecord, **fields: Any) -> Turn:
    """A Turn for a proactive event, tagged with its source and whether it is optional."""
    return Turn(text_in=event_turn_tag(event), source=TurnSource.EVENT, optional=is_optional_event(event), **fields)


def event_turn_tag(event: EventRecord) -> str:
    """Turn label for a proactive event; optional events are recognised by it (see is_silent_optional_turn)."""
    if is_track_limits_warning(event):
        return "[event:track_limits_warning]"
    return f"[event:{event.type}]"


def _finite_or_none(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite_or_none(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_or_none(v) for v in value]
    return value


def to_llm_json(value: Any, **kwargs: Any) -> str:
    """Serialize to strict JSON for LLM providers: NaN/inf become null instead of invalid tokens."""
    kwargs.setdefault("separators", (",", ":"))
    return json.dumps(_finite_or_none(value), allow_nan=False, **kwargs)


def is_silence_only_text(text: str | None) -> bool:
    """Return True when text contains only whitespace, tags, or silence marker words."""
    if text is None:
        return True
    stripped = _TAG_RE.sub("", text).strip().strip("[](){}.!?:;\"'").lower()
    return stripped in _SILENCE_MARKERS


def is_silent_optional_turn(turn: Turn) -> bool:
    """Return True when an optional proactive event turn stayed silent with no audio/tools."""
    return (
        turn.optional
        and not turn.audio_out
        and not turn.tool_calls
        and is_silence_only_text(turn.text_out)
    )


def compact_race_finish_summary(harness: Harness) -> dict[str, Any] | None:
    """Extract a compact race-finish summary strictly through Harness.call()."""
    res = harness.call("get_race_summary", {})
    if not res.available or not isinstance(res.data, dict):
        return None
    sess = res.data.get("session") or {}
    gaps = res.data.get("position_and_gaps") or {}
    strategy = res.data.get("strategy") or {}
    tyres = res.data.get("tyres") or {}
    raw = {
        "track": sess.get("track"),
        "session_type": sess.get("session_type"),
        "finishing_position": gaps.get("position"),
        "current_lap": sess.get("current_lap"),
        "total_laps": sess.get("total_laps"),
        "gap_to_leader_s": gaps.get("gap_to_leader_s"),
        "gap_ahead_s": gaps.get("gap_ahead_s"),
        "gap_behind_s": gaps.get("gap_behind_s"),
        "best_lap_time_ms": sess.get("best_lap_time_ms"),
        "pit_stops": strategy.get("pit_stops"),
        "tyre_compound": tyres.get("compound") if tyres.get("available") else None,
    }
    return {k: v for k, v in raw.items() if v is not None}


def compact_tyre_summary(harness: Harness) -> dict[str, Any] | None:
    """Extract a compact tyre summary strictly through Harness.call()."""
    res = harness.call("get_tyre_status", {})
    if not res.available or not isinstance(res.data, dict):
        return None
    raw = {
        "compound": res.data.get("compound"),
        "age_laps": res.data.get("age_laps"),
        "wear_summary": res.data.get("wear_summary"),
    }
    return {k: v for k, v in raw.items() if v is not None}


def compact_pit_context(harness: Harness) -> dict[str, Any] | None:
    """Extract compact pit/strategy context strictly through Harness.call()."""
    res = harness.call("get_race_summary", {})
    if not res.available or not isinstance(res.data, dict):
        return None
    sess = res.data.get("session") or {}
    gaps = res.data.get("position_and_gaps") or {}
    tyres = res.data.get("tyres") or {}
    fuel = res.data.get("fuel") or {}
    strategy = res.data.get("strategy") or {}
    conditions = res.data.get("conditions") or {}

    curr_lap = sess.get("current_lap")
    total_laps = sess.get("total_laps")
    laps_remaining = (
        laps_after_current(total_laps, curr_lap)
        if (
            isinstance(curr_lap, int)
            and isinstance(total_laps, int)
            and total_laps > 0
        )
        else None
    )
    session_section = {
        k: v
        for k, v in {
            "current_lap": curr_lap,
            "total_laps": total_laps,
            "laps_remaining": laps_remaining,
        }.items()
        if v is not None
    }
    position_section = {
        k: v
        for k, v in {
            "position": gaps.get("position"),
            "gap_to_leader_s": gaps.get("gap_to_leader_s"),
            "car_ahead": gaps.get("car_ahead"),
            "gap_ahead_s": gaps.get("gap_ahead_s"),
            "car_behind": gaps.get("car_behind"),
            "gap_behind_s": gaps.get("gap_behind_s"),
        }.items()
        if v is not None
    }
    tyres_section = (
        {
            k: v
            for k, v in {
                "compound": tyres.get("compound"),
                "age_laps": tyres.get("age_laps"),
                "wear_summary": tyres.get("wear_summary"),
            }.items()
            if v is not None
        }
        if tyres.get("available")
        else {}
    )
    refueling_allowed = fuel.get("refueling_allowed") if fuel.get("available") else None
    strategy_section = {
        k: v
        for k, v in {
            "pit_stops": strategy.get("pit_stops"),
            "estimated_tyre_laps_to_cliff": strategy.get("estimated_tyre_laps_to_cliff"),
            "refueling_allowed": refueling_allowed,
            "fuel_saving_needed": strategy.get("fuel_saving_needed"),
            "pit_needed_for_fuel": (
                strategy.get("pit_needed_for_fuel")
                if refueling_allowed is not False
                else None
            ),
            "fuel_remaining_laps": fuel.get("fuel_remaining_laps") if fuel.get("available") else None,
            "fuel_margin_laps": fuel.get("margin_laps") if fuel.get("available") else None,
            "wing_damage_fl_pct": strategy.get("wing_damage_fl_pct"),
            "wing_damage_fr_pct": strategy.get("wing_damage_fr_pct"),
            "safety_car": conditions.get("safety_car"),
            "weather_condition": conditions.get("weather_condition"),
            "rain_pct": conditions.get("rain_pct"),
            "rain_chance_pct": conditions.get("rain_chance_pct"),
        }.items()
        if v is not None
    }
    context = {
        k: v
        for k, v in {
            "session": session_section,
            "position": position_section,
            "tyres": tyres_section,
            "strategy": strategy_section,
        }.items()
        if v
    }
    return context or None


def _prompt_track_limits_warning(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str:
    summary = event.payload.get("summary") or "Track limits warning"
    return (
        f"{header} OPTIONAL, gentle reminder (lap {event.lap}): a cut was counted against "
        f"track limits. Race control: {summary}. If it is worth saying now, give ONE short, "
        "calm sentence: note the running total if known and to keep it inside the lines. "
        "No alarm, no lecture, never call it a penalty. If you reminded the driver very "
        "recently or they are mid-battle, reply with only the word: silent. "
        f"Event: {ev_json}"
    )


def _prompt_race_finished(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    summary = compact_race_finish_summary(harness)
    summary_line = (
        f" Summary: {to_llm_json(summary, separators=(',', ':'))}"
        if summary
        else ""
    )
    return (
        f"{header} Chequered flag! The race/session has finished (lap={event.lap}). "
        "Announce the finish and finishing position, tailoring your tone to the result "
        "(celebrate a win or podium, commend solid points, or encourage after a tough finish)."
        f"{summary_line} Event: {ev_json}"
    )


_CATEGORY_ADVICE: dict[PenaltyCategory, str] = {
    PenaltyCategory.WARNING: "It is only a warning; say so and advise how to avoid further warnings.",
    PenaltyCategory.LAP_INVALIDATED: "Only the lap time is deleted; it is not a penalty.",
    PenaltyCategory.DISQUALIFICATION: "The driver is disqualified from the session; say so plainly and calmly.",
}


def _prompt_penalty_issued(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    if is_track_limits_warning(event):
        return _prompt_track_limits_warning(event, harness, header, ev_json)
    summary = event.payload.get("summary")
    category = event.payload.get("category")
    known_category = penalty_category(category)
    seconds = event.payload.get("penalty_seconds")
    stop_go = event.payload.get("stop_go_seconds")
    lines = [f"{header} Race control decision on lap {event.lap}."]
    if summary:
        lines.append(f"Decision: {summary} (category={category}).")
    if seconds is not None:
        lines.append(f"This IS a {seconds} second time penalty.")
    elif stop_go is not None:
        lines.append(
            f"This IS a {stop_go} second stop-and-go penalty, served by stopping in the pit box; "
            "it is not a time penalty added to the result."
        )
    else:
        lines.append(
            "There is NO time penalty in this decision: never mention seconds or a time "
            "penalty unless penalty_seconds is present."
        )
    if known_category in _CATEGORY_ADVICE:
        lines.append(_CATEGORY_ADVICE[known_category])
    lines.append(f"Inform the driver clearly and concisely. Event: {ev_json}")
    return " ".join(lines)


def _prompt_penalty_served(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    served = event.payload.get("penalty")
    if served == PenaltyKind.SERVED_WHILE_STOPPED:
        return (
            f"{header} The driver's penalty was served while stopped in the pit box (lap "
            f"{event.lap}); the game does not say whether it was a stop-and-go or a time "
            "penalty added to the stop. Confirm the penalty is served in one short line "
            f"without naming its type. Event: {ev_json}"
        )
    kind = "stop-and-go" if served == PenaltyKind.STOP_GO else "drive-through"
    return (
        f"{header} The driver has served the {kind} penalty (lap {event.lap}). Confirm it is "
        "done in one short line; do not mention any other penalty unless asked. "
        f"Event: {ev_json}"
    )


_STRAIGHT_MODE_LABELS: dict[NativeCode, str] = {
    NativeCode.PARTIAL_STRAIGHT_MODE_STARTED: "Partial Straight Mode enabled (restricted active aero)",
    NativeCode.PARTIAL_STRAIGHT_MODE_ENDED: "Partial Straight Mode ended (full Straight Mode restored)",
}
_OVERTAKE_MODE_STATES: dict[NativeCode, str] = {
    NativeCode.OVERTAKE_MODE_ENABLED: "enabled",
    NativeCode.OVERTAKE_MODE_DISABLED: "disabled",
}


def _prompt_drs_state_changed(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    native_code = event.payload.get("native_code")
    if native_code in _STRAIGHT_MODE_LABELS:
        label = _STRAIGHT_MODE_LABELS[NativeCode(native_code)]
        return (
            f"{header} Race control update (lap={event.lap}): {label}. "
            f"Inform the driver briefly using Straight Mode terminology. Event: {ev_json}"
        )
    if native_code in _OVERTAKE_MODE_STATES:
        ov_state = _OVERTAKE_MODE_STATES[NativeCode(native_code)]
        return (
            f"{header} Race control update (lap={event.lap}): Overtake Mode {ov_state}. "
            f"Inform the driver briefly. Event: {ev_json}"
        )
    enabled = event.payload.get("enabled")
    state = "enabled" if enabled is True else ("disabled" if enabled is False else "changed")
    return (
        f"{header} Race control update (lap={event.lap}): DRS {state}. "
        f"Inform the driver briefly. Event: {ev_json}"
    )


def _prompt_tyre_wear_warning(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    tyre_summary = compact_tyre_summary(harness)
    tyre_line = (
        f" Tyres: {to_llm_json(tyre_summary, separators=(',', ':'))}"
        if tyre_summary
        else ""
    )
    stage = _TYRE_WEAR_STAGES.get(str(event.payload.get("stage")), "")
    return (
        f"{header} Tyre wear warning (lap={event.lap}): {stage}{ev_json}.{tyre_line} "
        "Warn the driver concisely with key wear details."
    )


_TYRE_WEAR_STAGES = {
    "approaching": "the most worn tyre is nearing the wear cliff (cliff_pct). ",
    "at_cliff": "the most worn tyre has reached the wear cliff (cliff_pct): grip will fall away. ",
}


def _prompt_low_fuel(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    fuel_res = harness.call("get_fuel_status", {})
    fuel_data = (
        fuel_res.data
        if fuel_res.available and isinstance(fuel_res.data, dict)
        else None
    )
    fuel_summary = (
        {
            k: v
            for k, v in {
                "fuel_remaining_laps": fuel_data.get("fuel_remaining_laps"),
                "margin_laps": fuel_data.get("margin_laps"),
                "refueling_allowed": fuel_data.get("refueling_allowed"),
                "fuel_saving_needed": fuel_data.get("fuel_saving_needed"),
            }.items()
            if v is not None
        }
        if fuel_data is not None
        else None
    )
    fuel_line = (
        f" Fuel: {to_llm_json(fuel_summary, separators=(',', ':'))}"
        if fuel_summary
        else ""
    )
    refueling_allowed = (
        fuel_data.get("refueling_allowed")
        if fuel_data is not None and "refueling_allowed" in fuel_data
        else is_refueling_allowed(harness.active_game_id())
    )
    if refueling_allowed is False:
        return (
            f"{header} Low fuel warning (lap={event.lap}): {ev_json}.{fuel_line} "
            "Warn the driver concisely about the fuel range/margin and advise fuel saving "
            "(lift-and-coast, short-shifting, or lean fuel mix). Refueling is prohibited in F1 — "
            "NEVER tell the driver to pit to refuel."
        )
    return (
        f"{header} Low fuel warning (lap={event.lap}): {ev_json}.{fuel_line} "
        "Warn the driver concisely with remaining fuel range and margin."
    )


def _prompt_weather_change(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    kind = event.payload.get("kind")
    if kind == "forecast":
        outlook = (
            "rain is likely soon. It is NOT raining yet: say it is the forecast, never that it is raining"
            if event.payload.get("rain_likely")
            else "rain is no longer expected"
        )
        return (
            f"{header} Weather forecast update (lap={event.lap}): {outlook}. "
            f"Give a concise radio update. Event: {ev_json}"
        )
    if kind == "rain":
        return (
            f"{header} Rain on track changed (lap={event.lap}): {event.payload.get('previous')} to "
            f"{event.payload.get('current')}, {event.payload.get('direction')}. Give a concise radio update "
            f"on the conditions and what they mean for grip and tyres. Event: {ev_json}"
        )
    return (
        f"{header} Weather or track conditions changed (lap={event.lap}): {ev_json}. "
        "Give a concise radio update on the weather direction."
    )


def _prompt_pit_entry(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    pit_ctx = compact_pit_context(harness)
    context_line = (
        f" Context: {to_llm_json(pit_ctx, separators=(',', ':'))}"
        if pit_ctx
        else ""
    )
    return (
        f"{header} Player entered the pit lane (lap={event.lap}). "
        "Acknowledge pit entry concisely and note relevant current tyres, position, "
        "or remaining strategy context (e.g. laps remaining, damage, or fuel/tyre plan)."
        f"{context_line} Event: {ev_json}"
    )


def _prompt_pit_exit(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    pit_ctx = compact_pit_context(harness)
    context_line = (
        f" Context: {to_llm_json(pit_ctx, separators=(',', ':'))}"
        if pit_ctx
        else ""
    )
    return (
        f"{header} Player exited the pit lane (lap={event.lap}). "
        "Update the driver concisely on: (1) fitted tyres (compound and fresh/age), "
        "(2) rejoin position and cars ahead/behind, and (3) remaining race strategy "
        "(laps remaining, pit stops done, tyre/fuel outlook to the finish)."
        f"{context_line} Event: {ev_json}"
    )


def _prompt_lap_completed(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    highlights = lap_completed_highlights(event.payload)
    lap_num = event.payload.get("lap_number", event.lap)
    lap_time = event.payload.get("lap_time") or "unknown time"
    delta_prev = event.payload.get("delta_to_prev_ms")
    delta_text = (
        f" Delta to previous lap: {ms_to_s(float(delta_prev)):+.3f}s."
        if delta_prev is not None
        else ""
    )
    highlight_text = ", ".join(highlights) if highlights else "completed"
    return (
        f"{header} Lap {lap_num} completed in {lap_time}: {highlight_text}.{delta_text} "
        f"Tell the driver in ONE short sentence. Event: {ev_json}"
    )


def _prompt_position_changed(event: EventRecord, harness: Harness, header: str, ev_json: str) -> str | None:
    prev_pos = event.payload.get("previous_position")
    new_pos = event.payload.get("new_position")
    delta = int(event.payload.get("delta") or 0)
    if delta > 0:
        change = f"GAINED {delta} place{'s' if delta != 1 else ''}"
    elif delta < 0:
        abs_d = abs(delta)
        change = f"LOST {abs_d} place{'s' if abs_d != 1 else ''}"
    else:
        change = "changed position"
    after_pit_stop = bool(event.payload.get("after_pit_stop"))
    neighbour_parts: list[str] = []
    ahead = event.payload.get("car_ahead")
    if isinstance(ahead, dict) and ahead.get("driver_name"):
        gap_s = ahead.get("gap_s")
        gap_str = (
            f" (+{float(gap_s):.1f}s)"
            if isinstance(gap_s, (int, float)) and 0 < float(gap_s) < 30
            else ""
        )
        neighbour_parts.append(
            f"Car ahead: P{ahead.get('position')} {ahead['driver_name']}{gap_str}."
        )
    behind = event.payload.get("car_behind")
    if isinstance(behind, dict) and behind.get("driver_name"):
        gap_s = behind.get("gap_s")
        gap_str = (
            f" (-{float(gap_s):.1f}s)"
            if isinstance(gap_s, (int, float)) and 0 < float(gap_s) < 30
            else ""
        )
        neighbour_parts.append(
            f"Car behind: P{behind.get('position')} {behind['driver_name']}{gap_str}."
        )
    neighbours = " ".join(neighbour_parts)
    pit_suffix = " after the pit stop" if after_pit_stop else ""
    neighbour_section = f"{neighbours} " if neighbours else ""
    return (
        f"{header} Position update (lap={event.lap}): the driver {change}: "
        f"P{prev_pos} \u2192 P{new_pos}{pit_suffix}. {neighbour_section}"
        "Confirm the new position and how many places were gained or lost in ONE short sentence. "
        f"Never say there was no position change. Event: {ev_json}"
    )


# Event type -> its proactive prompt (None falls back to the generic prompt).
_PROMPTS: dict[str, Callable[[EventRecord, Harness, str, str], str | None]] = {
    EventType.RACE_FINISHED: _prompt_race_finished,
    EventType.PENALTY_ISSUED: _prompt_penalty_issued,
    EventType.PENALTY_SERVED: _prompt_penalty_served,
    EventType.DRS_STATE_CHANGED: _prompt_drs_state_changed,
    EventType.TYRE_WEAR_WARNING: _prompt_tyre_wear_warning,
    EventType.LOW_FUEL: _prompt_low_fuel,
    EventType.WEATHER_CHANGE: _prompt_weather_change,
    EventType.PIT_ENTRY: _prompt_pit_entry,
    EventType.PIT_EXIT: _prompt_pit_exit,
    EventType.LAP_COMPLETED: _prompt_lap_completed,
    EventType.POSITION_CHANGED: _prompt_position_changed,
}


def format_proactive_event_prompt(event: EventRecord, harness: Harness) -> str:
    """Format a proactive radio call prompt for an event using live Harness context."""
    header = (
        "[PROACTIVE RADIO CALL — speak immediately to the driver over team radio "
        "in 1-2 short radio sentences]"
    )
    ev_json = to_llm_json(event.payload, separators=(",", ":"))
    formatter = _PROMPTS.get(event.type)
    prompt = formatter(event, harness, header, ev_json) if formatter is not None else None
    if prompt is not None:
        return prompt
    return (
        f"{header} Race event [{event.type}] (lap={event.lap}, critical={event.critical}): "
        f"{ev_json}"
    )


def format_silent_event_text(event: EventRecord) -> str:
    """Format a silent background context update string for an event."""
    text = f"Race event [{event.type}] (lap={event.lap}, critical={event.critical}): {to_llm_json(event.payload)}"
    return f"[Silent background update — do not announce or respond to this] {text}"


def build_race_context_snapshot(harness: Harness, *, event_limit: int = 5, turn_limit: int = 6) -> dict[str, Any]:
    """Build a compact race-state snapshot strictly through Harness.call() and recent_conversation()."""
    summary_res = harness.call("get_race_summary", {})
    events_res = harness.call("get_recent_events", {"n": event_limit})
    types_res = harness.call("get_event_types", {})
    recent_turns = [
        {
            "lap": t.lap,
            "kind": t.turn_kind,
            "driver": t.text_in,
            "engineer": t.text_out,
        }
        for t in harness.recent_conversation(limit=turn_limit)
        if not t.cancelled
    ]
    return {
        "race_summary": summary_res.to_dict(),
        "recent_events": events_res.to_dict(),
        "subscriptions": types_res.to_dict(),
        "recent_conversation": recent_turns,
    }
