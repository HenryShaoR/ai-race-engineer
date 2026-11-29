"""Contract every registered game spec meets (a new game gets these checks for free)."""

from __future__ import annotations

import pytest

from racing.common.canonical import CANONICAL_FIELDS, Provenance
from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.field_map import FieldMapDecoder
from racing.sampler.game_spec import GameSpec, ShmGameSpec
from racing.sampler.registry import GAME_SPECS

SPECS = {spec.game_id: spec for spec in GAME_SPECS}


def _decoders(spec: GameSpec):
    yield spec.decoder()
    if spec.extension() is not None:
        yield spec.decoder(composite=True)


@pytest.mark.parametrize("game_id", sorted(SPECS))
def test_capabilities_cover_every_canonical_field(game_id: str) -> None:
    for decoder in _decoders(SPECS[game_id]):
        caps = decoder.capabilities()
        assert set(CANONICAL_FIELDS) <= set(caps)
        assert set(caps.values()) <= {Provenance.NATIVE, Provenance.UNAVAILABLE}


@pytest.mark.parametrize("game_id", sorted(SPECS))
def test_native_capabilities_are_the_field_map_plus_the_overrides(game_id: str) -> None:
    for decoder in _decoders(SPECS[game_id]):
        if not isinstance(decoder, FieldMapDecoder):
            continue  # F1 auto-detect delegates to the F1 25/26 decoders
        native = {f for f, p in decoder.capabilities().items() if p == Provenance.NATIVE}
        provided = set(decoder.field_map) | {f for o in decoder._overrides for f in o.provides}
        assert native == provided
        assert provided <= set(CANONICAL_FIELDS), provided - set(CANONICAL_FIELDS)


@pytest.mark.parametrize("game_id", sorted(SPECS))
def test_an_empty_snapshot_decodes(game_id: str) -> None:
    for decoder in _decoders(SPECS[game_id]):
        frame = decoder.decode(RawSnapshot(timestamp_s=1.0, slots={}))
        assert frame.timestamp_s == 1.0
        assert frame.native_events == []


@pytest.mark.parametrize("game_id", sorted(g for g, s in SPECS.items() if isinstance(s, ShmGameSpec)))
def test_shared_memory_blocks_are_named_and_sized(game_id: str) -> None:
    blocks = SPECS[game_id].block_specs()
    assert blocks
    for channel, block in blocks.items():
        assert channel and block.name and block.size > 0


@pytest.mark.parametrize("game_id", sorted(SPECS))
def test_live_buffer_builds_from_the_default_config(game_id: str) -> None:
    cfg = SamplerConfig()
    cfg.games.acc.broadcast.enabled = False  # would open a UDP socket
    buffer = SPECS[game_id].build_live_buffer(cfg)
    assert hasattr(buffer, "snapshot")
    assert SPECS[game_id].describe_live(cfg)


@pytest.mark.parametrize("game_id", sorted(g for g, s in SPECS.items() if s.transport == "udp"))
def test_udp_games_describe_their_configured_address(game_id: str) -> None:
    cfg = SamplerConfig()
    cfg.games.f1.udp.host = "192.168.1.50"
    cfg.games.f1.udp.port = 20799
    assert SPECS[game_id].describe_live(cfg) == "udp=192.168.1.50:20799"
