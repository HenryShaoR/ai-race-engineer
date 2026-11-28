"""GameRegistry mapping game IDs to buffers and decoders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.shm import ShmBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.maps.ac import AC_SPEC, AcSpec
from racing.sampler.decoders.maps.acc import ACC_SPEC
from racing.sampler.decoders.maps.f1 import (
    F1AutoDecoder,
    F1_25_SPEC,
    F1_26_SPEC,
    classify_f1_packet,
)


@dataclass(frozen=True)
class GameProfile:
    """Factory bundle for one supported racing game."""

    game_id: str
    build_decoder: Callable[[], GameDecoder]
    build_live_buffer: Callable[[SamplerConfig], TelemetryBuffer]
    transport: str = "udp"


class GameRegistry:
    """Registry of supported games and decoder profiles."""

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


def default_registry() -> GameRegistry:
    """Build the default GameRegistry: F1 over UDP, AC and ACC over shared memory."""
    registry = GameRegistry()
    for game_id, decoder_fn in (
        ("f1", F1AutoDecoder),
        ("f1_25", F1_25_SPEC.build_decoder),
        ("f1_26", F1_26_SPEC.build_decoder),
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
    for spec in (AC_SPEC, ACC_SPEC):
        registry.register(shm_profile(spec))
    return registry


def shm_profile(spec: AcSpec) -> GameProfile:
    """Build a shared-memory GameProfile for an AC-family spec."""
    return GameProfile(
        game_id=spec.game_id,
        build_decoder=spec.build_decoder,
        build_live_buffer=lambda cfg: ShmBuffer(spec.block_specs(), stall_s=cfg.shm_stall_s),
        transport="shm",
    )
