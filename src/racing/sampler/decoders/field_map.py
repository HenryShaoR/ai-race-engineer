"""Data-driven FieldMapDecoder with automatic capabilities, incremental decode, and sanity checks."""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FuelState,
    NativeCode,
    NativeEvent,
    OwnCarState,
    Provenance,
    RewindInfo,
    SessionState,
    StandingsState,
    TyresState,
    WeatherState,
)
from racing.sampler.buffers.base import RawEvent, RawSnapshot
from racing.sampler.decoders.base import ALL_CANONICAL_FIELDS, GameDecoder

ExtractorFn = Callable[[bytes, Mapping[str, Any]], Any]
TransformFn = Callable[[Any], Any]
EventDecoderFn = Callable[[RawEvent], NativeEvent | None]
OverrideFn = Callable[[RawSnapshot, CanonicalFrame, set[str]], None]


@dataclass(frozen=True)
class SlotTiming:
    """Per-slot simulation clock and frame counters extracted from a raw packet header."""

    session_uid: str | None
    game_time_s: float
    frame_id: int | None = None
    overall_frame_id: int | None = None


SlotTimingFn = Callable[[str, bytes], SlotTiming | None]


@dataclass(frozen=True)
class FieldSpec:
    """Mapping from one canonical field path to a transport channel extractor and bounds."""

    channel: str
    extractor: ExtractorFn
    transform: TransformFn | None = None
    min_val: float | None = None
    max_val: float | None = None


def _ensure_domain(frame: CanonicalFrame, domain: str, game_id: str) -> Any:
    current = getattr(frame, domain)
    if current is not None:
        return current
    factories: dict[str, Callable[[], Any]] = {
        "session": lambda: SessionState(game_id=game_id, session_uid=""),
        "standings": StandingsState,
        "own_car": OwnCarState,
        "fuel": FuelState,
        "tyres": TyresState,
        "weather": WeatherState,
        "flags": FlagsState,
    }
    created = factories[domain]()
    setattr(frame, domain, created)
    return created


def _get_field_path(frame: CanonicalFrame, path: str) -> Any:
    obj: Any = frame
    for part in path.split("."):
        if obj is None:
            return None
        obj = getattr(obj, part)
    return obj


def _set_field_path(frame: CanonicalFrame, path: str, value: Any, game_id: str) -> None:
    parts = path.split(".")
    target = _ensure_domain(frame, parts[0], game_id)
    for part in parts[1:-1]:
        target = getattr(target, part)
    setattr(target, parts[-1], value)


def _within_bounds(value: Any, spec: FieldSpec) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return True
    # Games expose float sentinels (e.g. AC's sessionTimeLeft is +inf in untimed sessions);
    # NaN/inf compare oddly against bounds and are not representable in strict JSON.
    if isinstance(value, float) and not math.isfinite(value):
        return False
    if spec.min_val is not None and value < spec.min_val:
        return False
    if spec.max_val is not None and value > spec.max_val:
        return False
    return True


class FieldMapDecoder(GameDecoder):
    """Generic decoder driven by a per-game field map, incremental sequence tracking, and sanity checks."""

    def __init__(
        self,
        *,
        game_id: str,
        field_map: Mapping[str, FieldSpec],
        all_fields: Iterable[str] = ALL_CANONICAL_FIELDS,
        event_decoder: EventDecoderFn | None = None,
        overrides: Iterable[OverrideFn] = (),
        override_channels: Mapping[str, tuple[str, ...]] | None = None,
        native_override_fields: Iterable[str] = (),
        extra_channels: Iterable[str] = (),
        slot_timing_extractor: SlotTimingFn | None = None,
    ) -> None:
        self.game_id = game_id
        self.field_map = dict(field_map)
        self._all_fields = tuple(all_fields)
        self._event_decoder = event_decoder
        self._overrides = list(overrides)
        self._override_channels = dict(override_channels or {})
        self._native_override_fields = set(native_override_fields)
        self._extra_channels = set(extra_channels)
        self._slot_timing_extractor = slot_timing_extractor

        self._channel_fields: dict[str, list[tuple[str, FieldSpec]]] = {}
        for field_path, spec in self.field_map.items():
            self._channel_fields.setdefault(spec.channel, []).append((field_path, spec))

        self._capabilities = self._compute_capabilities()
        self._last_seq: dict[str, int] = {}
        self._parsed_cache: dict[str, Any] = {}
        self._cached_frame: CanonicalFrame | None = None
        self._last_session_uid: str | None = None
        self._last_timing_session_uid: str | None = None
        self._last_game_time_s: float | None = None
        self._last_frame_id: int | None = None
        self._min_valid_overall_frame: int | None = None
        self._pending_flbk: NativeEvent | None = None

    @property
    def last_seq(self) -> dict[str, int]:
        """Return the last decoded sequence number per slot channel."""
        return dict(self._last_seq)

    def capabilities(self) -> dict[str, Provenance]:
        return dict(self._capabilities)

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        decoded_events = self._decode_raw_events(raw)
        for ev in decoded_events:
            if ev.code == NativeCode.FLASHBACK:
                self._pending_flbk = ev

        changed_channels: set[str] = set()
        for channel, slot in raw.slots.items():
            if self._last_seq.get(channel) != slot.seq:
                changed_channels.add(channel)
                self._last_seq[channel] = slot.seq

        slot_timings: dict[str, SlotTiming] = {}
        if self._slot_timing_extractor is not None:
            for ch, slot in raw.slots.items():
                timing = self._slot_timing_extractor(ch, slot.data)
                if timing is not None:
                    slot_timings[ch] = timing

        rewind_info: RewindInfo | None = None
        changed_timed = [ch for ch in changed_channels if ch in slot_timings]
        if changed_timed:
            newest_ch = max(changed_timed, key=lambda ch: raw.slots[ch].seq)
            nt = slot_timings[newest_ch]
            if (
                nt.session_uid
                and self._last_timing_session_uid
                and nt.session_uid != self._last_timing_session_uid
            ):
                self._last_game_time_s = None
                self._last_frame_id = None
                self._min_valid_overall_frame = None
                self._pending_flbk = None
            if nt.session_uid:
                self._last_timing_session_uid = nt.session_uid

            clock_regressed = (
                self._last_game_time_s is not None
                and nt.game_time_s < self._last_game_time_s - 0.5
                and (
                    nt.frame_id is None
                    or self._last_frame_id is None
                    or nt.frame_id < self._last_frame_id
                )
            )
            flbk_triggered = self._pending_flbk is not None and (
                (
                    self._last_game_time_s is not None
                    and nt.game_time_s < self._last_game_time_s - 0.05
                )
                or (
                    nt.frame_id is not None
                    and self._last_frame_id is not None
                    and nt.frame_id < self._last_frame_id
                )
                or (self._last_game_time_s in (None, 0.0) and nt.game_time_s == 0.0)
            )
            if clock_regressed or flbk_triggered:
                source = "native_event" if self._pending_flbk is not None else "clock_regression"
                from_gt = (
                    self._last_game_time_s
                    if self._last_game_time_s is not None
                    else nt.game_time_s
                )
                flbk_payload = self._pending_flbk.payload if self._pending_flbk is not None else {}
                to_gt = (
                    nt.game_time_s
                    if (nt.game_time_s > 0.0 or "flashback_session_time_s" not in flbk_payload)
                    else float(flbk_payload["flashback_session_time_s"])
                )
                to_fid = (
                    nt.frame_id
                    if (nt.game_time_s > 0.0 or "flashback_frame_identifier" not in flbk_payload)
                    else int(flbk_payload["flashback_frame_identifier"])
                )
                rewind_info = RewindInfo(
                    from_game_time_s=from_gt,
                    to_game_time_s=to_gt,
                    to_frame_id=to_fid,
                    source=source,
                )
                self._pending_flbk = None
                self._min_valid_overall_frame = nt.overall_frame_id
                self._cached_frame = None
                self._last_game_time_s = to_gt
                self._last_frame_id = nt.frame_id

        if self._min_valid_overall_frame is not None:
            valid_slots = {
                ch: slot
                for ch, slot in raw.slots.items()
                if ch not in slot_timings
                or slot_timings[ch].overall_frame_id is None
                or slot_timings[ch].overall_frame_id >= self._min_valid_overall_frame
            }
        else:
            valid_slots = raw.slots
        active_changed = {ch for ch in changed_channels if ch in valid_slots}

        if rewind_info is None:
            valid_timed = [ch for ch in active_changed if ch in slot_timings]
            if valid_timed:
                newest_valid_ch = max(valid_timed, key=lambda ch: valid_slots[ch].seq)
                nt_valid = slot_timings[newest_valid_ch]
                if not (
                    nt_valid.game_time_s == 0.0
                    and self._last_game_time_s is not None
                    and self._last_game_time_s > 0.0
                ):
                    self._last_game_time_s = nt_valid.game_time_s
                self._last_frame_id = nt_valid.frame_id

        if self._cached_frame is None:
            frame = CanonicalFrame(
                timestamp_s=raw.timestamp_s,
                provenance=dict(self._capabilities),
            )
        else:
            frame = deepcopy(self._cached_frame)
            frame.timestamp_s = raw.timestamp_s
            frame.native_events = []
            frame.rewind = None

        for channel in active_changed:
            slot = valid_slots[channel]
            self._decode_channel_fields(frame, channel, slot.data, slot.timestamp_s)

        if active_changed and self._overrides:
            override_raw = RawSnapshot(
                timestamp_s=raw.timestamp_s,
                slots=valid_slots,
                events=raw.events,
            )
            for override in self._overrides:
                override(override_raw, frame, active_changed)
            for domain, channels in self._override_channels.items():
                timestamps = [
                    valid_slots[ch].timestamp_s
                    for ch in channels
                    if ch in valid_slots and ch in active_changed
                ]
                if timestamps:
                    frame.freshness[domain] = max(
                        frame.freshness.get(domain, 0.0), max(timestamps)
                    )

        if rewind_info is None:
            self._apply_sanity_checks(frame)
        frame.native_events = decoded_events
        frame.game_time_s = self._last_game_time_s
        frame.rewind = rewind_info

        cached = deepcopy(frame)
        cached.native_events = []
        cached.rewind = None
        self._cached_frame = cached
        return frame

    def _compute_capabilities(self) -> dict[str, Provenance]:
        native_fields = set(self.field_map.keys()) | self._native_override_fields
        caps: dict[str, Provenance] = {}
        for field_path in self._all_fields:
            caps[field_path] = (
                Provenance.NATIVE if field_path in native_fields else Provenance.UNAVAILABLE
            )
        for field_path in native_fields:
            caps.setdefault(field_path, Provenance.NATIVE)
        return caps

    def _decode_channel_fields(
        self,
        frame: CanonicalFrame,
        channel: str,
        payload: bytes,
        slot_ts: float,
    ) -> None:
        field_entries = self._channel_fields.get(channel, [])
        if not field_entries:
            return
        updated_domains: set[str] = set()
        for field_path, spec in field_entries:
            try:
                value = spec.extractor(payload, self._parsed_cache)
                if value is not None and spec.transform is not None:
                    value = spec.transform(value)
            except Exception:
                continue
            if value is None or not _within_bounds(value, spec):
                continue
            _set_field_path(frame, field_path, value, self.game_id)
            updated_domains.add(field_path.split(".")[0])

        for domain in updated_domains:
            frame.freshness[domain] = max(frame.freshness.get(domain, 0.0), slot_ts)

    def _apply_sanity_checks(self, frame: CanonicalFrame) -> None:
        curr_uid = frame.session.session_uid if frame.session is not None else None
        prev = self._cached_frame

        if curr_uid and curr_uid != self._last_session_uid:
            self._last_session_uid = curr_uid
            return

        if prev is None:
            return

        if frame.own_car is not None and prev.own_car is not None:
            prev_lap = prev.own_car.current_lap
            curr_lap = frame.own_car.current_lap
            if prev_lap is not None and curr_lap is not None and curr_lap < prev_lap:
                frame.own_car.current_lap = prev_lap

        if frame.fuel is not None and prev.fuel is not None:
            prev_fuel = prev.fuel.fuel_in_tank_kg
            curr_fuel = frame.fuel.fuel_in_tank_kg
            in_pits = frame.own_car.in_pits if frame.own_car is not None else None
            if (
                prev_fuel is not None
                and curr_fuel is not None
                and in_pits is False
                and curr_fuel > prev_fuel + 0.05
            ):
                frame.fuel.fuel_in_tank_kg = prev_fuel

    def _decode_raw_events(self, raw: RawSnapshot) -> list[NativeEvent]:
        if self._event_decoder is None:
            return []
        events: list[NativeEvent] = []
        for raw_evt in raw.events:
            decoded = self._event_decoder(raw_evt)
            if decoded is not None:
                events.append(decoded)
        return events
