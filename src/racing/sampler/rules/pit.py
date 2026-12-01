"""Pit lane entry and exit detection rule with tyre, position, and strategy context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from racing.common.canonical import CanonicalFrame, DriverStanding
from racing.common.events.catalog import EventType
from racing.common.race_math import laps_after_current
from racing.common.tyre_sets import TyreSet
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.neighbors import neighbor_context


class PitRule(EventRule):
    """Emits pit_entry and pit_exit events when the player enters or leaves the pit lane."""

    def __init__(self) -> None:
        self._entry_ts: float | None = None
        self._entry_lap: int | None = None
        self._entry_position: int | None = None
        self._entry_compound: str | None = None
        self._entry_tyre_age_laps: int | None = None
        self._entry_tyre_set: TyreSet | None = None
        self._stop_seq: int = 0

    def reset(self) -> None:
        self._entry_ts = None
        self._entry_lap = None
        self._entry_position = None
        self._entry_compound = None
        self._entry_tyre_age_laps = None
        self._entry_tyre_set = None
        self._stop_seq = 0

    def _clear_entry_state(self) -> None:
        self._entry_ts = None
        self._entry_lap = None
        self._entry_position = None
        self._entry_compound = None
        self._entry_tyre_age_laps = None
        self._entry_tyre_set = None

    @staticmethod
    def _tyre_snapshot(frame: CanonicalFrame) -> dict[str, Any] | None:
        if frame.tyres is None:
            return None
        compound = frame.tyres.visual_compound or frame.tyres.compound
        age_laps = frame.tyres.age_laps
        wears = [
            w
            for w in (
                frame.tyres.fl.wear_pct,
                frame.tyres.fr.wear_pct,
                frame.tyres.rl.wear_pct,
                frame.tyres.rr.wear_pct,
            )
            if w is not None
        ]
        max_wear = round(float(max(wears)), 1) if wears else None
        raw: dict[str, Any] = {
            "compound": compound,
            "age_laps": age_laps,
            "max_wear_pct": max_wear,
        }
        cleaned = {k: v for k, v in raw.items() if v is not None}
        return cleaned or None

    @staticmethod
    def _player_standing(frame: CanonicalFrame) -> DriverStanding | None:
        if frame.standings is None or not frame.standings.entries:
            return None
        p_idx = frame.standings.player_car_index
        if p_idx is not None:
            for entry in frame.standings.entries:
                if entry.car_index == p_idx:
                    return entry
        curr_pos = frame.own_car.position if frame.own_car is not None else None
        if curr_pos is not None:
            for entry in frame.standings.entries:
                if entry.position == curr_pos:
                    return entry
        return None

    @classmethod
    def _player_pit_stops(cls, frame: CanonicalFrame) -> int | None:
        entry = cls._player_standing(frame)
        return entry.pit_stops if entry is not None else None

    @staticmethod
    def _laps_remaining(frame: CanonicalFrame) -> tuple[int | None, int | None]:
        total_laps = frame.session.total_laps if frame.session is not None else None
        curr_lap = frame.own_car.current_lap if frame.own_car is not None else None
        if total_laps is not None and total_laps > 0 and curr_lap is not None:
            return int(total_laps), laps_after_current(total_laps, curr_lap)
        return (int(total_laps) if total_laps is not None and total_laps > 0 else None), None

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if not ctx.pit_entry and not ctx.pit_exit:
            return []
        snap = _PitSnapshot.of(frame, self)
        emitted: list[EmittedEvent] = []
        if ctx.pit_entry:
            emitted.append(self._entry_event(frame, snap))
        if ctx.pit_exit:
            emitted.append(self._exit_event(frame, snap))
        return emitted

    def _entry_event(self, frame: CanonicalFrame, snap: _PitSnapshot) -> EmittedEvent:
        self._stop_seq += 1
        self._entry_ts = frame.timestamp_s
        self._entry_lap = snap.lap
        self._entry_position = snap.position
        self._entry_compound = snap.compound
        self._entry_tyre_age_laps = snap.age_laps
        self._entry_tyre_set = TyreSet.of(frame.tyres)
        own = frame.own_car
        payload = snap.payload(
            {
                "lap": snap.lap,
                "position": snap.position,
                "total_laps": snap.total_laps,
                "laps_remaining": snap.laps_remaining,
                "pit_stops": snap.pit_stops,
                "tyres": snap.tyres,
                "fuel_remaining_laps": snap.fuel_remaining_laps,
                "fuel_margin_laps": snap.fuel_margin_laps,
                "wing_damage_fl_pct": _damage(own.wing_damage_fl_pct if own is not None else None),
                "wing_damage_fr_pct": _damage(own.wing_damage_fr_pct if own is not None else None),
            }
        )
        return self._event(EventType.PIT_ENTRY, frame, snap, payload)

    def _exit_event(self, frame: CanonicalFrame, snap: _PitSnapshot) -> EmittedEvent:
        duration_s = (
            round(frame.timestamp_s - self._entry_ts, 1)
            if (self._entry_ts is not None and frame.timestamp_s >= self._entry_ts)
            else None
        )
        before = self._entry_position
        delta = (before - snap.position) if (before is not None and snap.position is not None) else None
        previous_compound = self._entry_compound
        tyre_changed = _tyre_changed(previous_compound, self._entry_tyre_age_laps, snap.compound, snap.age_laps)
        corners = _changed_corners(self._entry_tyre_set, TyreSet.of(frame.tyres))
        if corners:
            tyre_changed = True
        self._clear_entry_state()
        payload = snap.payload(
            {
                "lap": snap.lap,
                "position": snap.position,
                "position_before_pit": before,
                "position_delta": delta,
                "pit_lane_duration_s": duration_s,
                "pit_stops": snap.pit_stops,
                "total_laps": snap.total_laps,
                "laps_remaining": snap.laps_remaining,
                "previous_compound": previous_compound,
                "tyre_changed": tyre_changed,
                # Which corners got a fresh tyre, when not all four did (one can be changed alone).
                "tyres_changed_corners": corners if corners and len(corners) < 4 else None,
                "tyres": snap.tyres,
                "fuel_remaining_laps": snap.fuel_remaining_laps,
                "fuel_margin_laps": snap.fuel_margin_laps,
            }
        )
        return self._event(EventType.PIT_EXIT, frame, snap, payload)

    def _event(
        self, event_type: EventType, frame: CanonicalFrame, snap: _PitSnapshot, payload: dict[str, Any]
    ) -> EmittedEvent:
        return EmittedEvent.from_catalog(
            event_type=event_type,
            lap=snap.lap,
            created_at=frame.timestamp_s,
            dedupe_key=f"{event_type.value}:{self._stop_seq}:{snap.lap}",
            payload=payload,
        )


def _rounded(value: float | None) -> float | None:
    return round(float(value), 2) if value is not None else None


def _damage(pct: float | None) -> float | None:
    return round(float(pct), 1) if (pct is not None and pct > 0.0) else None


def _changed_corners(entry: TyreSet | None, exit_set: TyreSet | None) -> list[str]:
    return exit_set.changed_corners(entry) if entry is not None and exit_set is not None else []


def _tyre_changed(
    entry_compound: str | None, entry_age: int | None, compound: str | None, age: int | None
) -> bool | None:
    """True for a new compound or younger tyres, False for the same set, None when unknown."""
    if entry_compound is not None and compound is not None and compound != entry_compound:
        return True
    if age is not None and entry_age is not None and age < entry_age:
        return True
    if entry_compound is not None and compound == entry_compound:
        return False
    return None


@dataclass(frozen=True)
class _PitSnapshot:
    """Facts both pit events report, read once from the frame."""

    lap: int | None
    position: int | None
    total_laps: int | None
    laps_remaining: int | None
    pit_stops: int | None
    tyres: dict[str, Any] | None
    fuel_remaining_laps: float | None
    fuel_margin_laps: float | None
    neighbors: dict[str, Any]

    @property
    def compound(self) -> str | None:
        return self.tyres.get("compound") if self.tyres is not None else None

    @property
    def age_laps(self) -> int | None:
        return self.tyres.get("age_laps") if self.tyres is not None else None

    @classmethod
    def of(cls, frame: CanonicalFrame, rule: PitRule) -> _PitSnapshot:
        own = frame.own_car
        pos = int(own.position) if (own is not None and own.position is not None and own.position > 0) else None
        total_laps, laps_remaining = rule._laps_remaining(frame)
        fuel = frame.fuel
        return cls(
            lap=own.current_lap if own is not None else None,
            position=pos,
            total_laps=total_laps,
            laps_remaining=laps_remaining,
            pit_stops=rule._player_pit_stops(frame),
            tyres=rule._tyre_snapshot(frame),
            fuel_remaining_laps=_rounded(fuel.fuel_remaining_laps if fuel is not None else None),
            fuel_margin_laps=_rounded(fuel.fuel_margin_laps if fuel is not None else None),
            neighbors=neighbor_context(frame, pos),
        )

    def payload(self, raw: dict[str, Any]) -> dict[str, Any]:
        payload = {k: v for k, v in raw.items() if v is not None}
        payload.update(self.neighbors)
        return payload
