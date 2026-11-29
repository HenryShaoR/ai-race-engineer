"""update_config: edits keep comments, invalid edits never reach the file, writes are atomic."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from racing.common import config_file
from racing.common.config_file import read_raw, update_config

ORIGINAL = """\
# My setup
log_level: INFO  # keep it quiet
sampler:
  # which game
  game_id: acc
  games:
    f1:
      udp:
        port: 20777
voice:
  providers:
    gemini:
      api_key: secret-key
"""


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(ORIGINAL, encoding="utf-8")
    return path


def test_set_and_unset_keep_comments_and_order(cfg: Path) -> None:
    pytest.importorskip("ruamel.yaml")
    result = update_config(cfg, {"sampler.games.f1.udp.port": 20800, "voice.strategy": "turn_based"},
                           unset=["log_level"])
    text = cfg.read_text(encoding="utf-8")
    assert result.comments_kept
    assert "# My setup" in text and "# which game" in text
    assert "port: 20800" in text and "log_level" not in text
    assert text.index("sampler:") < text.index("voice:")
    assert result.config.sampler.games.f1.udp.port == 20800
    assert result.config.voice.strategy == "turn_based"
    assert read_raw(cfg)["voice"]["providers"]["gemini"]["api_key"] == "secret-key"


def test_untouched_nulls_stay_written_as_null(tmp_path: Path) -> None:
    pytest.importorskip("ruamel.yaml")
    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  providers:\n    gemini:\n      base_url: null\n", encoding="utf-8")
    update_config(path, {"voice.strategy": "turn_based", "voice.realtime.endpoint": None})
    text = path.read_text(encoding="utf-8")
    assert "base_url: null" in text and "endpoint: null" in text


def test_windows_line_endings_are_kept(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"# mine\r\nlog_level: INFO\r\nsampler:\r\n  game_id: acc\r\n")
    update_config(path, {"log_level": "DEBUG"})
    data = path.read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") and b"log_level: DEBUG\r\n" in data


def test_unset_removes_parents_it_leaves_empty(cfg: Path) -> None:
    update_config(cfg, unset=["sampler.games.f1.udp.port"])
    assert "games" not in read_raw(cfg)["sampler"]


def test_an_invalid_edit_leaves_the_file_untouched(cfg: Path) -> None:
    before = cfg.read_bytes()
    with pytest.raises(ValueError, match="sampler.games.f1.udp.port must be 1-65535"):
        update_config(cfg, {"sampler.games.f1.udp.port": 0})
    with pytest.raises(ValueError, match="moved to sampler.games.f1.udp.port"):
        update_config(cfg, {"sampler.udp_port": 20800})
    assert cfg.read_bytes() == before
    assert not cfg.with_name("config.yaml.bak").exists()
    assert [p.name for p in cfg.parent.iterdir()] == ["config.yaml"]  # no temp files left behind


def test_a_dry_run_validates_without_writing(cfg: Path) -> None:
    before = cfg.read_bytes()
    result = update_config(cfg, {"log_level": "DEBUG"}, dry_run=True)
    assert result.config.log_level == "DEBUG"
    assert cfg.read_bytes() == before and not cfg.with_name("config.yaml.bak").exists()


def test_saving_leaves_no_backup_copy(cfg: Path) -> None:
    update_config(cfg, {"log_level": "DEBUG"})  # a copy would duplicate the API keys on disk
    assert [p.name for p in cfg.parent.iterdir()] == ["config.yaml"]


def test_a_missing_file_is_created(tmp_path: Path) -> None:
    path = tmp_path / "new" / "config.yaml"
    update_config(path, {"sampler.games.f1.udp.host": "0.0.0.0"})
    assert read_raw(path) == {"sampler": {"games": {"f1": {"udp": {"host": "0.0.0.0"}}}}}


def test_without_ruamel_it_still_saves_but_says_comments_were_lost(cfg: Path) -> None:
    with mock.patch.object(config_file, "_round_trip", return_value=None):
        result = update_config(cfg, {"log_level": "DEBUG"})
    assert not result.comments_kept
    assert read_raw(cfg)["log_level"] == "DEBUG"
    assert "# My setup" not in cfg.read_text(encoding="utf-8")
