"""GameRegistry mapping game IDs to buffers and decoders."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from racing.common.config import SamplerConfig
from racing.sampler.buffers.acc_broadcast import (
    AccBroadcastBuffer,
    resolve_client_settings,
)
from racing.sampler.buffers.base import TelemetryBuffer
from racing.sampler.buffers.composite import CompositeBuffer
from racing.sampler.buffers.shm import ShmBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.maps.ac import AC_SPEC, AcSpec
from racing.sampler.decoders.maps.acc import ACC_SPEC, AccSpec
from racing.sampler.decoders.maps.ams2 import AMS2_SPEC
from racing.sampler.decoders.maps.f1 import (
    F1_25_SPEC,
    F1_26_SPEC,
    F1AutoDecoder,
    classify_f1_packet,
)
from racing.sampler.decoders.maps.lmu import LmuSpec
from racing.sampler.decoders.maps.rf2 import RF2_SPEC, Rf2FamilySpec


@dataclass(frozen=True)
class GameProfile:
    """Factory bundle for one supported racing game."""

    game_id: str
    build_decoder: Callable[[], GameDecoder]
    build_live_buffer: Callable[[SamplerConfig], TelemetryBuffer]
    transport: str = "udp"
    # Optional second transport (ACC: UDP broadcasting next to shared memory).
    build_composite_decoder: Callable[[], GameDecoder] | None = None
    composite_enabled: Callable[[SamplerConfig], bool] = lambda _cfg: False

    def decoder(self, *, composite: bool = False) -> GameDecoder:
        """Build the decoder; ``composite`` selects the variant that also reads the second transport."""
        if composite and self.build_composite_decoder is not None:
            return self.build_composite_decoder()
        return self.build_decoder()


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
    """Build the default GameRegistry: F1 over UDP; AC, ACC, rF2, LMU and AMS2 over shared memory."""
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
    registry.register(ac_profile(AC_SPEC))
    registry.register(acc_profile(ACC_SPEC))
    registry.register(rf2_profile(RF2_SPEC))
    registry.register(lmu_profile())
    registry.register(GameProfile(
        game_id=AMS2_SPEC.game_id,
        build_decoder=AMS2_SPEC.build_decoder,
        build_live_buffer=lambda cfg: ShmBuffer(AMS2_SPEC.block_specs(), stall_s=cfg.shm_stall_s),
        transport="shm",
    ))
    return registry


def shm_profile(spec: AcSpec) -> GameProfile:
    """Build a shared-memory GameProfile for an AC-family spec."""
    return GameProfile(
        game_id=spec.game_id,
        build_decoder=spec.build_decoder,
        build_live_buffer=lambda cfg: ShmBuffer(spec.block_specs(), stall_s=cfg.shm_stall_s),
        transport="shm",
    )


logger = logging.getLogger("racing.sampler.registry")


def build_acc_broadcast_buffer(cfg: SamplerConfig) -> AccBroadcastBuffer:
    """ACC broadcasting client from config, with ``auto`` values read from broadcasting.json."""
    bc = cfg.acc_broadcast
    port, password, command_password, warnings = resolve_client_settings(
        port=bc.port, password=bc.password, command_password=bc.command_password
    )
    for warning in warnings:
        logger.warning(warning)
    return AccBroadcastBuffer(
        host=bc.host,
        port=port,
        connection_password=password,
        command_password=command_password,
        update_interval_ms=bc.update_ms,
    )


def ac_profile(spec: AcSpec) -> GameProfile:
    """AC: shared memory, plus our in-game app's block (other cars) when enabled."""

    def live_buffer(cfg: SamplerConfig) -> TelemetryBuffer:
        return ShmBuffer(spec.with_app(cfg.ac_app.enabled).block_specs(), stall_s=cfg.shm_stall_s)

    return GameProfile(
        game_id=spec.game_id,
        build_decoder=spec.build_decoder,
        build_live_buffer=live_buffer,
        transport="shm",
        build_composite_decoder=spec.with_app().build_decoder,
        composite_enabled=lambda cfg: cfg.ac_app.enabled,
    )


def acc_profile(spec: AccSpec) -> GameProfile:
    """ACC: shared memory, plus the UDP broadcasting API when enabled (CompositeBuffer)."""
    base = shm_profile(spec)

    def live_buffer(cfg: SamplerConfig) -> TelemetryBuffer:
        shm = base.build_live_buffer(cfg)
        if not cfg.acc_broadcast.enabled:
            return shm
        return CompositeBuffer([shm, build_acc_broadcast_buffer(cfg)], required=[True, False])

    return GameProfile(
        game_id=spec.game_id,
        build_decoder=spec.build_decoder,
        build_live_buffer=live_buffer,
        transport="shm",
        build_composite_decoder=spec.with_broadcast().build_decoder,
        composite_enabled=lambda cfg: cfg.acc_broadcast.enabled,
    )


def rf2_profile(spec: Rf2FamilySpec) -> GameProfile:
    """rFactor 2: the shared-memory plugin's telemetry and scoring blocks."""
    return GameProfile(
        game_id=spec.game_id,
        build_decoder=spec.build_decoder,
        build_live_buffer=lambda cfg: ShmBuffer(spec.block_specs(), stall_s=cfg.shm_stall_s),
        transport="shm",
    )


def lmu_profile() -> GameProfile:
    """Le Mans Ultimate: the built-in LMU_Data export, or the rF2 plugin (sampler.lmu.source).

    The decoder reads either source, so recordings replay whichever one they captured.
    """
    return GameProfile(
        game_id="lmu",
        build_decoder=LmuSpec().build_decoder,
        build_live_buffer=lambda cfg: ShmBuffer(
            LmuSpec(source=cfg.lmu.source).block_specs(), stall_s=cfg.shm_stall_s
        ),
        transport="shm",
    )
