"""Phase 5: rF2 shared-memory plugin installer (synthetic install folders, no real game)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from racing.devtools.install_rf2_plugin import (
    DLL_NAME,
    ENABLED_KEY,
    TARGETS,
    InstallError,
    enable_in_config,
    install,
    main,
    plugin_enabled,
)

RF2 = TARGETS["rf2"]
EXISTING_CONFIG = {
    "TrackIR_rF2_Plugin.dll": {ENABLED_KEY: 1},
    "StockCarRules.dll": {ENABLED_KEY: 0, "Logging": 0},
}


def _rf2(tmp_path: Path, config: dict | None = EXISTING_CONFIG) -> Path:
    game = tmp_path / "rFactor 2"
    (game / "Bin64" / "Plugins").mkdir(parents=True)
    if config is not None:
        cfg = game / "UserData" / "player" / "CustomPluginVariables.JSON"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return game


def _install(game: Path, dll: Path | None, running: set[str] | None = None):
    return install(RF2, game, dll, processes=lambda: running or set(), version_of=lambda _p: "3.7.15.1")


def test_installs_dll_from_zip_and_enables(tmp_path: Path) -> None:
    game = _rf2(tmp_path)
    zpath = tmp_path / "rf2_sm_tools_3.7.15.1.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("Plugin/rFactor2SharedMemoryMapPlugin.dll", b"32-bit")
        zf.writestr(f"Plugin/{DLL_NAME}", b"64-bit dll")
    result = _install(game, zpath)
    assert result.copied and (game / "Bin64" / "Plugins" / DLL_NAME).read_bytes() == b"64-bit dll"
    data = json.loads(result.config.read_text(encoding="utf-8"))
    assert data[DLL_NAME] == {ENABLED_KEY: 1}
    assert data["StockCarRules.dll"] == {ENABLED_KEY: 0, "Logging": 0}  # others untouched
    assert result.backup is not None and json.loads(result.backup.read_text()) == EXISTING_CONFIG


def test_enables_existing_disabled_entry_and_keeps_options(tmp_path: Path) -> None:
    game = _rf2(tmp_path, {DLL_NAME: {ENABLED_KEY: 0, "DebugOutputLevel": 0}})
    (game / "Bin64" / "Plugins" / DLL_NAME).write_bytes(b"dll")
    result = _install(game, None)
    assert not result.copied
    assert json.loads(result.config.read_text())[DLL_NAME] == {ENABLED_KEY: 1, "DebugOutputLevel": 0}
    assert plugin_enabled(result.config) is True


def test_already_enabled_leaves_config_untouched(tmp_path: Path) -> None:
    game = _rf2(tmp_path, {DLL_NAME: {ENABLED_KEY: 1}})
    (game / "Bin64" / "Plugins" / DLL_NAME).write_bytes(b"dll")
    cfg = game / "UserData" / "player" / "CustomPluginVariables.JSON"
    before = cfg.read_bytes()
    result = _install(game, None)
    assert result.backup is None and cfg.read_bytes() == before


def test_creates_config_when_game_never_ran(tmp_path: Path) -> None:
    game = _rf2(tmp_path, config=None)
    dll = tmp_path / DLL_NAME
    dll.write_bytes(b"dll")
    result = _install(game, dll)
    assert json.loads(result.config.read_text()) == {DLL_NAME: {ENABLED_KEY: 1}}
    assert result.backup is None


def test_second_backup_does_not_overwrite_first(tmp_path: Path) -> None:
    cfg = tmp_path / "CustomPluginVariables.JSON"
    cfg.write_text(json.dumps({"a.dll": {ENABLED_KEY: 1}}))
    first = enable_in_config(cfg)
    cfg.write_text(json.dumps({DLL_NAME: {ENABLED_KEY: 0}}))
    second = enable_in_config(cfg, now=lambda: 0.0)
    assert first is not None and second is not None and first != second
    assert json.loads(first.read_text()) == {"a.dll": {ENABLED_KEY: 1}}


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("running", "is running"),
        ("bad_json", "not valid JSON"),
        ("no_dll", "rf2_sm_tools"),
        ("wrong_dll", "64-bit"),
    ],
)
def test_refusals_change_nothing(tmp_path: Path, setup: str, message: str) -> None:
    game = _rf2(tmp_path)
    cfg = game / "UserData" / "player" / "CustomPluginVariables.JSON"
    dll: Path | None = tmp_path / DLL_NAME
    dll.write_bytes(b"dll")
    running: set[str] = set()
    if setup == "running":
        running = {"rfactor2.exe"}
    elif setup == "bad_json":
        cfg.write_text("{ not json", encoding="utf-8")
    elif setup == "no_dll":
        dll = None
    elif setup == "wrong_dll":
        dll = tmp_path / "rFactor2SharedMemoryMapPlugin.dll"
        dll.write_bytes(b"32-bit")
    before = cfg.read_bytes()
    with pytest.raises(InstallError, match=message):
        _install(game, dll, running)
    assert cfg.read_bytes() == before
    if setup != "bad_json":
        assert not (game / "Bin64" / "Plugins" / DLL_NAME).exists()


def test_check_reports_without_changing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    game = _rf2(tmp_path)
    cfg = game / "UserData" / "player" / "CustomPluginVariables.JSON"
    before = cfg.read_bytes()
    assert main(["--game-path", str(game), "--check"]) == 2
    assert "not installed" in capsys.readouterr().out and cfg.read_bytes() == before


def test_lmu_null_config(tmp_path: Path) -> None:
    game = tmp_path / "Le Mans Ultimate"
    cfg = game / "UserData" / "player" / "CustomPluginVariables.JSON"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("null", encoding="utf-8")  # what LMU writes with no plugins configured
    assert plugin_enabled(cfg) is None
    dll = tmp_path / DLL_NAME
    dll.write_bytes(b"dll")
    result = install(TARGETS["lmu"], game, dll, processes=set, version_of=lambda _p: "3.7.15.1")
    assert (game / "Plugins" / DLL_NAME).is_file()
    assert json.loads(cfg.read_text()) == {DLL_NAME: {ENABLED_KEY: 1}}
    assert result.backup is not None and result.backup.read_text() == "null"
