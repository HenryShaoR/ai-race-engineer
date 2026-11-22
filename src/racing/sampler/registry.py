"""GameRegistry mapping game IDs to buffers and decoders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.maps.f1 import (
    build_f1_25_decoder,
    build_f1_26_decoder,
    classify_f1_packet,
)


@dataclass(frozen=True)
class GameProfile:
    """Factory bundle for one supported racing game."""

    game_id: str
    build_decoder: Callable[[], GameDecoder]
    build_live_buffer: Callable[[SamplerConfig], TelemetryBuffer]


class GameRegistry:
    """Registry of supported games and auto-detection profiles."""

    def __init__(self) -> None:
        self._profiles: dict[str, GameProfile] = {}

    def register(self, profile: GameProfile) -> None:
        self._profiles[profile.game_id] = profile

    def get(self, game_id: str) -> GameProfile:
        if game_id not in self._profiles:
            available = ", ".join(sorted(self._profiles)) or "none"
            raise KeyError(f"Unknown game_id {game_id!r} (registered: {available})")
        return self._profiles[game_id]

    def list_games(self) -> list[str]:
        return sorted(self._profiles)

    def resolve(self, game_id: str) -> GameProfile:
        """Resolve explicit game_id or default to the first registered game when 'auto'."""
        if game_id == "auto":
            if "f1" in self._profiles:
                return self._profiles["f1"]
            if not self._profiles:
                raise RuntimeError("No games registered in GameRegistry")
            return self._profiles[next(iter(self._profiles))]
        return self.get(game_id)


def default_registry() -> GameRegistry:
    """Build the default GameRegistry populated with Phase 1 games."""
    registry = GameRegistry()
    for game_id, decoder_fn in (
        ("f1", build_f1_25_decoder),
        ("f1_25", build_f1_25_decoder),
        ("f1_26", build_f1_26_decoder),
    ):
        registry.register(
            GameProfile(
                game_id=game_id,
                build_decoder=decoder_fn,
                build_live_buffer=lambda cfg: UdpBuffer(
                    host=cfg.udp_host,
                    port=cfg.udp_port,
                    classifier=classify_f1_packet,
                ),
            )
        )
    return registry
