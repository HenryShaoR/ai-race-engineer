"""Public F1 UDP map entrypoints supporting EA Sports F1 25 and F1 26 Season Pack."""

from __future__ import annotations

import struct
from typing import ClassVar

from racing.common.canonical import CanonicalFrame, Provenance
from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.field_map import FieldMapDecoder
from racing.sampler.game_spec import GameSpec
from racing.sampler.games.f1.f1_25 import (
    F1_25_SPEC,
    F1_HEADER_STRUCT,
    F125Spec,
    parse_f1_header,
)
from racing.sampler.games.f1.f1_26 import F1_26_SPEC

_F1_SPECS: dict[int, F125Spec] = {
    F1_25_SPEC.packet_format: F1_25_SPEC,
    F1_26_SPEC.packet_format: F1_26_SPEC,
}


def classify_f1_packet(payload: bytes) -> tuple[str, bool]:
    """Classify any F1 25 or F1 26 UDP datagram as (channel, is_event)."""
    return F1_26_SPEC.classify_packet(payload)


def f1_udp_buffer(cfg: SamplerConfig) -> UdpBuffer:
    """The F1 UDP listener; one classifier serves F1 25 and F1 26 packets."""
    udp = cfg.games.f1.udp
    return UdpBuffer(host=udp.host, port=udp.port, classifier=classify_f1_packet)


def f1_udp_description(cfg: SamplerConfig) -> str:
    """Where F1 live data comes from, for the startup log."""
    udp = cfg.games.f1.udp
    return f"udp={udp.host}:{udp.port}"


class F1AutoDecoder(GameDecoder):
    """F1 decoder ('f1') that selects F1 25 vs F1 26 dynamically from header m_packetFormat."""

    def __init__(self) -> None:
        self._delegate: FieldMapDecoder | None = None
        self._active_format: int | None = None
        self._default_capabilities: dict[str, Provenance] | None = None

    @property
    def game_id(self) -> str:
        return self._delegate.game_id if self._delegate is not None else "f1"

    def capabilities(self) -> dict[str, Provenance]:
        if self._delegate is not None:
            return self._delegate.capabilities()
        if self._default_capabilities is None:
            self._default_capabilities = F1_25_SPEC.build_decoder().capabilities()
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
            if fmt in _F1_SPECS and (best_seq is None or item.seq > best_seq):
                best_seq = item.seq
                best_format = fmt
        return best_format

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        detected = self._detect_format(raw)
        if detected is not None and detected != self._active_format:
            self._active_format = detected
            self._delegate = _F1_SPECS[detected].build_decoder()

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


class F1AutoSpec(GameSpec):
    """``f1``: F1 25 or F1 26, chosen per packet from its packet format."""

    game_id = "f1"
    transport = "udp"
    # One spec for both years: the packets say which one is running.
    process_names: ClassVar[tuple[str, ...]] = ("f1_25.exe", "f1_26.exe")

    def build_decoder(self) -> GameDecoder:
        return F1AutoDecoder()

    def build_base_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        return f1_udp_buffer(cfg)

    def describe_live(self, cfg: SamplerConfig) -> str:
        return f1_udp_description(cfg)


F1_AUTO_SPEC = F1AutoSpec()

__all__ = [
    "F1AutoDecoder",
    "F1_AUTO_SPEC",
    "F1_25_SPEC",
    "F1_26_SPEC",
    "F1_HEADER_STRUCT",
    "classify_f1_packet",
    "parse_f1_header",
]
