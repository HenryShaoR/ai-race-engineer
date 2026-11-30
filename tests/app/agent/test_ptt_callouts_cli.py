"""racing-ptt callouts / play-callout: test callouts without the engineer running."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from racing.app.agent.audio.cli import main as ptt_cli
from racing.app.agent.audio.player import MemoryAudioOutputStream


@pytest.fixture
def config(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"voice:\n  audio:\n    callouts_dir: {(tmp_path / 'callouts').as_posix()}\n", encoding="utf-8")
    with mock.patch("racing.common.config.CONFIG_PATH", cfg):
        yield cfg


def test_callouts_lists_every_fixed_callout_and_whether_it_is_recorded(config, capsys) -> None:
    assert ptt_cli(["callouts", "--json"]) == 0
    items = {i["clip"]: i for i in json.loads(capsys.readouterr().out)["items"]}
    assert items["yellow_flag"]["phrase"] and items["yellow_flag"]["recorded"] is False  # no WAVs in this folder
    assert "lap_completed" not in items  # spoken by the model, not a fixed callout


def test_play_callout_plays_the_clip_and_refuses_unknown_types(config, capsys) -> None:
    out = MemoryAudioOutputStream()
    assert ptt_cli(["play-callout", "yellow_flag", "--json"], output_stream=out) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["clip"] == "yellow_flag" and result["duration_ms"] > 0
    assert len(out.all_bytes()) > 0  # the fallback tone was played
    assert ptt_cli(["play-callout", "lap_completed"]) == 1
    assert "No callout clip" in capsys.readouterr().err


def test_variant_clips_are_listed_and_play_their_own_clip(config, capsys) -> None:
    assert ptt_cli(["callouts", "--json"]) == 0
    items = {i["clip"]: i for i in json.loads(capsys.readouterr().out)["items"]}
    assert items["virtual_safety_car"]["event_type"] == "safety_car"
    assert {"race_start", "safety_car_ending", "virtual_safety_car_ending"} <= items.keys()
    assert ptt_cli(["play-callout", "virtual_safety_car", "--json"], output_stream=MemoryAudioOutputStream()) == 0
    assert json.loads(capsys.readouterr().out)["clip"] == "virtual_safety_car"
