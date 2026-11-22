"""Public F1 UDP map entrypoints supporting EA Sports F1 25 and F1 26 Season Pack."""

from __future__ import annotations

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
