"""DecodeDriver: feeds synthetic channel payloads into a decoder the way a buffer would."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.decoders.base import GameDecoder


class DecodeDriver:
    """Keeps the latest slot per channel and bumps its seq on every update.

    Channel names are keyword arguments, so ``udp__car__5`` stands for ``udp.car.5``.
    """

    def __init__(self, decoder: GameDecoder) -> None:
        self.decoder = decoder
        self.slots: dict[str, RawSlot] = {}
        self.seq = 0

    def __call__(self, ts: float, **channels: bytes) -> CanonicalFrame:
        for ch, data in channels.items():
            ch = ch.replace("__", ".")
            self.seq += 1
            self.slots[ch] = RawSlot(ch, data, ts, self.seq)
        return self.decoder.decode(RawSnapshot(ts, dict(self.slots)))
