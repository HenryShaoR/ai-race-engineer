"""GameSpec: everything the sampler needs to know about one game, behind one interface.

A spec builds the game's decoder and its live buffer. Games with an optional second source
(ACC's UDP broadcasting, our AC in-game app) carry a ``TransportExtension``: when enabled
in the config it supplies the combined live buffer and the decoder that also reads it.
Recordings note which variant they captured (header transport ``composite``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar

from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer
from racing.sampler.decoders.base import GameDecoder


class TransportExtension(ABC):
    """An optional second data source next to a game's own transport."""

    #: Shown in the sampler's startup log, e.g. "UDP broadcasting".
    description: ClassVar[str]

    @abstractmethod
    def enabled(self, cfg: SamplerConfig) -> bool:
        """Whether the config turns this source on."""

    @abstractmethod
    def build_decoder(self) -> GameDecoder:
        """The decoder that reads the game's transport and this source."""

    @abstractmethod
    def build_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        """The live buffer for the game's transport and this source."""


class GameSpec(ABC):
    """One supported game."""

    game_id: str
    #: "udp" or "shm"; tells the user where data comes from.
    transport: ClassVar[str]
    #: Executable names that mean the game is running (``game_id: auto``); empty = never detected.
    process_names: ClassVar[tuple[str, ...]] = ()

    @abstractmethod
    def build_decoder(self) -> GameDecoder:
        """The decoder for the game's own transport."""

    @abstractmethod
    def build_base_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        """The live buffer for the game's own transport."""

    def extension(self) -> TransportExtension | None:
        return None

    # ------------------------------------------------------------------ derived

    def decoder(self, *, composite: bool = False) -> GameDecoder:
        """The decoder; ``composite`` selects the variant that also reads the extension."""
        ext = self.extension()
        return ext.build_decoder() if composite and ext is not None else self.build_decoder()

    def composite_enabled(self, cfg: SamplerConfig) -> bool:
        ext = self.extension()
        return ext is not None and ext.enabled(cfg)

    def build_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        ext = self.extension()
        if ext is not None and ext.enabled(cfg):
            return ext.build_live_buffer(cfg)
        return self.build_base_live_buffer(cfg)

    def describe_live(self, cfg: SamplerConfig) -> str:
        """Where live data comes from, for the startup log. A UDP game overrides this with its own address."""
        desc = "shared memory (game must run on this PC; waiting until it starts)"
        ext = self.extension()
        if ext is not None and ext.enabled(cfg):
            desc += f" + {ext.description}"
        return desc


class ShmGameSpec(GameSpec):
    """A game read from Windows shared-memory blocks."""

    transport: ClassVar[str] = "shm"

    @abstractmethod
    def block_specs(self) -> dict[str, ShmBlockSpec]:
        """Channel -> the named block it is read from."""

    def build_base_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        return ShmBuffer(self.block_specs(), stall_s=cfg.shm.stall_s)
