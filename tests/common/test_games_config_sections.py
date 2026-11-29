"""Each game's config section exists in the config dataclasses (so the editor can show it)."""

from __future__ import annotations

from dataclasses import fields

from racing.common.config import GamesConfig
from racing.common.games import GAMES, config_section_for
from racing.sampler.registry import default_registry


def test_every_game_section_is_a_games_config_field() -> None:
    sections = {f.name for f in fields(GamesConfig)}
    for game_id, rules in GAMES.items():
        assert rules.config_section is None or rules.config_section in sections, game_id
    # And every section belongs to some game.
    assert sections == {r.config_section for r in GAMES.values()} - {None}


def test_every_registered_game_has_rules() -> None:
    assert set(default_registry().list_games()) <= set(GAMES)


def test_config_section_for() -> None:
    assert config_section_for("f1_25") == "f1"
    assert config_section_for("ACC") == "acc"
    assert config_section_for("rf2") is None
    assert config_section_for("nope") is None
    assert config_section_for(None) is None
