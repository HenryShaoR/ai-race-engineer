"""Public F1 UDP map entrypoints supporting EA Sports F1 25 and F1 26 Season Pack."""

from __future__ import annotations

import struct

from racing.common.canonical import CanonicalFrame, Provenance
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.field_map import FieldMapDecoder
from racing.sampler.decoders.maps.f1_25 import (
    F125Spec,
    F1_25_SPEC,
    F1_HEADER_STRUCT,
    F1Header,
    PACKET_CAR_DAMAGE,
    PACKET_CAR_STATUS,
    PACKET_CAR_TELEMETRY,
    PACKET_EVENT,
    PACKET_LAP_DATA,
    PACKET_PARTICIPANTS,
    PACKET_SESSION,
    parse_f1_header,
)
from racing.sampler.decoders.maps.f1_26 import (
    F126Spec,
    F1_26_SPEC,
    PACKET_CAR_TELEMETRY_2,
)

F1_FIELD_MAP = F1_25_SPEC.build_field_map()


def classify_f1_packet(payload: bytes) -> tuple[str, bool]:
    """Classify any F1 25 or F1 26 UDP datagram as (channel, is_event)."""
    return F1_26_SPEC.classify_packet(payload)


def build_f1_25_decoder() -> FieldMapDecoder:
    """Build a FieldMapDecoder for the official F1 25 UDP specification (22 cars)."""
    return F1_25_SPEC.build_decoder()


def build_f1_26_decoder() -> FieldMapDecoder:
    """Build a FieldMapDecoder for the F1 26 Season Pack UDP specification (24 cars)."""
    return F1_26_SPEC.build_decoder()


def build_f1_decoder(spec_year: int = 2025) -> FieldMapDecoder:
    """Build an F1 decoder for spec_year 2025 (default) or 2026."""
    if spec_year == 2025:
        return build_f1_25_decoder()
    if spec_year == 2026:
        return build_f1_26_decoder()
    raise ValueError(f"Unsupported F1 UDP spec year: {spec_year}")


class F1AutoDecoder(GameDecoder):
    """F1 decoder alias ('f1') that detects 2025 vs 2026 UDP format dynamically."""

    def __init__(self) -> None:
        self._delegate: FieldMapDecoder | None = None
        self._active_format: int | None = None
        self._default_capabilities: dict[str, Provenance] = build_f1_25_decoder().capabilities()

    @property
    def game_id(self) -> str:
        return self._delegate.game_id if self._delegate is not None else "f1"

    @property
    def active_spec_year(self) -> int | None:
        return self._active_format

    @property
    def last_seq(self) -> dict[str, int]:
        return self._delegate.last_seq if self._delegate is not None else {}

    def capabilities(self) -> dict[str, Provenance]:
        if self._delegate is not None:
            return self._delegate.capabilities()
        return dict(self._default_capabilities)

    @staticmethod
    def _extract_packet_format(data: bytes) -> int | None:
        if len(data) < F1_HEADER_STRUCT.size:
            return None
        return int(struct.unpack_from("<H", data, 0)[0])

    @classmethod
    def _detect_format(cls, raw: RawSnapshot) -> int | None:
        best_seq: int | None = None
        best_format: int | None = None
        for item in (*raw.slots.values(), *raw.events):
            fmt = cls._extract_packet_format(item.data)
            if fmt in (2025, 2026) and (best_seq is None or item.seq > best_seq):
                best_seq = item.seq
                best_format = fmt
        return best_format

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        detected = self._detect_format(raw)
        if detected is not None and detected != self._active_format:
            self._active_format = detected
            self._delegate = (
                build_f1_26_decoder() if detected == 2026 else build_f1_25_decoder()
            )

        if self._delegate is None:
            return CanonicalFrame(
                timestamp_s=raw.timestamp_s,
                provenance=self.capabilities(),
            )

        has_mixed = any(
            (fmt := self._extract_packet_format(item.data)) is not None
            and fmt != self._active_format
            for item in (*raw.slots.values(), *raw.events)
        )
        if has_mixed:
            filtered_slots = {
                ch: slot
                for ch, slot in raw.slots.items()
                if self._extract_packet_format(slot.data) == self._active_format
            }
            filtered_events = tuple(
                ev
                for ev in raw.events
                if self._extract_packet_format(ev.data) == self._active_format
            )
            raw = RawSnapshot(
                timestamp_s=raw.timestamp_s,
                slots=filtered_slots,
                events=filtered_events,
            )

        return self._delegate.decode(raw)


def build_f1_auto_decoder() -> F1AutoDecoder:
    """Build an auto-detecting F1 decoder ('f1') supporting both F1 25 and F1 26 specs."""
    return F1AutoDecoder()


pack_f1_header = F1_25_SPEC.pack_header
pack_f1_session_packet = F1_25_SPEC.pack_session_packet
pack_f1_lap_data_packet = F1_25_SPEC.pack_lap_data_packet
pack_f1_participants_packet = F1_25_SPEC.pack_participants_packet
pack_f1_car_telemetry_packet = F1_25_SPEC.pack_car_telemetry_packet
pack_f1_car_status_packet = F1_25_SPEC.pack_car_status_packet
pack_f1_car_damage_packet = F1_25_SPEC.pack_car_damage_packet
pack_f1_event_packet = F1_25_SPEC.pack_event_packet

__all__ = [
    "F125Spec",
    "F126Spec",
    "F1AutoDecoder",
    "F1Header",
    "F1_25_SPEC",
    "F1_26_SPEC",
    "F1_FIELD_MAP",
    "F1_HEADER_STRUCT",
    "PACKET_CAR_DAMAGE",
    "PACKET_CAR_STATUS",
    "PACKET_CAR_TELEMETRY",
    "PACKET_CAR_TELEMETRY_2",
    "PACKET_EVENT",
    "PACKET_LAP_DATA",
    "PACKET_PARTICIPANTS",
    "PACKET_SESSION",
    "build_f1_25_decoder",
    "build_f1_26_decoder",
    "build_f1_auto_decoder",
    "build_f1_decoder",
    "classify_f1_packet",
    "pack_f1_car_damage_packet",
    "pack_f1_car_status_packet",
    "pack_f1_car_telemetry_packet",
    "pack_f1_event_packet",
    "pack_f1_header",
    "pack_f1_lap_data_packet",
    "pack_f1_participants_packet",
    "pack_f1_session_packet",
    "parse_f1_header",
]
