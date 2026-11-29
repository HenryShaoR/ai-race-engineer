"""layout_check presets take their blocks and setup hints from the game specs."""

from __future__ import annotations

import pytest

from racing.devtools.layout_check import PRESETS, RF2_PLUGIN_BLOCKS
from racing.sampler.games.rf2.lmu import LMU_PLUGIN_SPEC
from racing.sampler.registry import default_registry


def _declared(game_id: str) -> list:
    specs = [default_registry().get(game_id), *([LMU_PLUGIN_SPEC] if game_id == "lmu" else [])]
    return [b for spec in specs for b in spec.block_specs().values()]


@pytest.mark.parametrize("game_id", sorted(PRESETS))
def test_each_preset_probes_every_block_its_specs_declare(game_id: str) -> None:
    preset = PRESETS[game_id]
    names = [b.name for b in _declared(game_id)]
    assert set(names) <= set(preset.mappings)
    assert list(preset.mappings[: len(set(names))]) == list(dict.fromkeys(names))  # spec blocks first
    assert len(preset.mappings) == len(set(preset.mappings))


@pytest.mark.parametrize("game_id", sorted(PRESETS))
def test_setup_hints_are_the_specs_missing_hints(game_id: str) -> None:
    hint = PRESETS[game_id].setup_hint
    for block in _declared(game_id):
        assert block.missing_hint and block.missing_hint in hint


def test_research_only_blocks_are_not_read_by_any_decoder() -> None:
    read = {b.name for g in PRESETS for b in _declared(g)}
    assert read.isdisjoint(RF2_PLUGIN_BLOCKS)
    assert {"LMUSharedMem", *RF2_PLUGIN_BLOCKS} <= set(PRESETS["lmu"].mappings)
