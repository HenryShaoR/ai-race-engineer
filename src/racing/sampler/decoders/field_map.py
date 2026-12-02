"""Data-driven FieldMapDecoder with automatic capabilities, incremental decode, and sanity checks."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from racing.common.canonical import (
    CANONICAL_FIELDS,
    CanonicalFrame,
    FlagsState,
    FuelState,
    NativeEvent,
    OwnCarState,
    Provenance,
    SessionState,
    StandingsState,
    TyresState,
    WeatherState,
)
from racing.sampler.buffers.base import RawEvent, RawSnapshot
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.components.game_clock import GameClock
from racing.sampler.decoders.overrides import FrameOverride, freshness_channels

logger = logging.getLogger("racing.sampler.decoder")

ExtractorFn = Callable[[bytes, Mapping[str, Any]], Any]
# Parse-cache key under which the tick's view is available to extractors (see view_field).
VIEW_KEY = "view"
TransformFn = Callable[[Any], Any]
EventDecoderFn = Callable[[RawEvent], NativeEvent | None]


@dataclass(frozen=True)
class FieldSpec:
    """Mapping from one canonical field path to a transport channel extractor and bounds."""

    channel: str
    extractor: ExtractorFn
    transform: TransformFn | None = None
    min_val: float | None = None
    max_val: float | None = None

    def accepts(self, value: Any) -> bool:
        """False for a number outside the bounds, or NaN/inf; anything else is accepted."""
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return True
        # Games expose float sentinels (e.g. AC's sessionTimeLeft is +inf in untimed sessions);
        # NaN/inf compare oddly against bounds and are not representable in strict JSON.
        if isinstance(value, float) and not math.isfinite(value):
            return False
        if self.min_val is not None and value < self.min_val:
            return False
        return self.max_val is None or value <= self.max_val


def view_field(fn: Callable[[Any], Any]) -> ExtractorFn:
    """Extractor reading the tick's parsed view instead of the raw slot bytes."""

    def extract(_payload: bytes, cache: Mapping[str, Any]) -> Any:
        view = cache.get(VIEW_KEY)
        return fn(view) if view is not None else None

    return extract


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


def _set_field_path(frame: CanonicalFrame, path: str, value: Any, game_id: str) -> None:
    parts = path.split(".")
    target = _ensure_domain(frame, parts[0], game_id)
    for part in parts[1:-1]:
        target = getattr(target, part)
    setattr(target, parts[-1], value)


class FieldMapDecoder(GameDecoder):
    """Generic decoder driven by a per-game field map, incremental sequence tracking, and sanity checks."""

    def __init__(
        self,
        *,
        game_id: str,
        field_map: Mapping[str, FieldSpec],
        all_fields: Iterable[str] = CANONICAL_FIELDS,
        event_decoder: EventDecoderFn | None = None,
        overrides: Iterable[FrameOverride[Any]] = (),
        clock: GameClock | None = None,
    ) -> None:
        self.game_id = game_id
        self.field_map = dict(field_map)
        self._all_fields = tuple(all_fields)
        self._event_decoder = event_decoder
        self._overrides = list(overrides)
        self._override_channels = freshness_channels(self._overrides)
        self._native_override_fields = {f for o in self._overrides for f in o.provides}
        # The tick's parsed view (see prepare); None when the snapshot holds nothing usable.
        self.view: Any = None
        self._clock = clock

        self._channel_fields: dict[str, list[tuple[str, FieldSpec]]] = {}
        for field_path, spec in self.field_map.items():
            self._channel_fields.setdefault(spec.channel, []).append((field_path, spec))

        self._capabilities = self._compute_capabilities()
        self._last_seq: dict[str, int] = {}
        self._parsed_cache: dict[str, Any] = {}
        self._cached_frame: CanonicalFrame | None = None
        self._last_session_uid: str | None = None
        # Field paths whose extractor raised: logged once each, so a bad offset is visible.
        self._failed_fields: set[str] = set()

    @property
    def overrides(self) -> tuple[FrameOverride[Any], ...]:
        """The overrides that fill fields the field map cannot."""
        return tuple(self._overrides)

    @property
    def last_seq(self) -> dict[str, int]:
        """Return the last decoded sequence number per slot channel."""
        return dict(self._last_seq)

    def capabilities(self) -> dict[str, Provenance]:
        return dict(self._capabilities)

    def prepare(self, raw: RawSnapshot) -> tuple[RawSnapshot, Any]:
        """Hook: filter the snapshot and parse it once into a view for extractors and overrides.

        The default keeps the snapshot and has no view.
        """
        return raw, None

    def derive_events(self, view: Any, frame: CanonicalFrame) -> list[NativeEvent]:
        """Hook: native events derived from the view (state changes the game reports no event for)."""
        return []

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        raw, self.view = self.prepare(raw)
        self._parsed_cache[VIEW_KEY] = self.view
        frame = self._decode_snapshot(raw)
        if self.view is not None:
            frame.native_events.extend(self.derive_events(self.view, frame))
        return frame

    def _decode_snapshot(self, raw: RawSnapshot) -> CanonicalFrame:
        events = self._decode_raw_events(raw)
        changed = self._changed_channels(raw)
        reading = self._clock.observe(raw.slots, changed, events) if self._clock is not None else None
        slots = reading.valid_slots if reading is not None else raw.slots
        rewind = reading.rewind if reading is not None else None
        if rewind is not None:
            self._cached_frame = None  # the cached state is from the future now

        frame = self._next_frame(raw.timestamp_s)
        active = {ch for ch in changed if ch in slots}
        for channel in active:
            slot = slots[channel]
            self._decode_channel_fields(frame, channel, slot.data, slot.timestamp_s)
        if active:
            self._apply_overrides(RawSnapshot(timestamp_s=raw.timestamp_s, slots=slots, events=raw.events), frame, active)
        if rewind is None:
            self._apply_sanity_checks(frame)

        frame.native_events = events
        frame.game_time_s = reading.game_time_s if reading is not None else None
        frame.rewind = rewind
        cached = deepcopy(frame)
        cached.native_events = []
        cached.rewind = None
        self._cached_frame = cached
        return frame

    def _changed_channels(self, raw: RawSnapshot) -> set[str]:
        """Channels whose slot sequence moved since the last decode."""
        changed = set()
        for channel, slot in raw.slots.items():
            if self._last_seq.get(channel) != slot.seq:
                changed.add(channel)
                self._last_seq[channel] = slot.seq
        return changed

    def _next_frame(self, timestamp_s: float) -> CanonicalFrame:
        """A copy of the last frame (fields keep their value until a slot updates them)."""
        if self._cached_frame is None:
            return CanonicalFrame(timestamp_s=timestamp_s, provenance=dict(self._capabilities))
        frame = deepcopy(self._cached_frame)
        frame.timestamp_s = timestamp_s
        return frame

    def _apply_overrides(self, raw: RawSnapshot, frame: CanonicalFrame, active: set[str]) -> None:
        if self.view is not None:
            for override in self._overrides:
                if override.triggered_by(active) and override.applies(self.view):
                    override.apply(self.view, raw, frame)
        for domain, channels in self._override_channels.items():
            timestamps = [raw.slots[ch].timestamp_s for ch in channels if ch in raw.slots and ch in active]
            if timestamps:
                frame.freshness[domain] = max(frame.freshness.get(domain, 0.0), max(timestamps))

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

    def _log_extract_failure(self, field_path: str) -> None:
        """Warn (with the traceback) the first time a field fails to decode; it stays unset."""
        if field_path in self._failed_fields:
            return
        self._failed_fields.add(field_path)
        logger.warning("%s: decoding %s failed; the field stays unset", self.game_id, field_path, exc_info=True)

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
                self._log_extract_failure(field_path)
                continue
            if value is None or not spec.accepts(value):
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
