"""game_id auto: the running game is found by its process and kept until that process exits."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from racing.common.config import load_config
from racing.sampler import main as sampler_main
from racing.sampler.detect import GameDetector, running_processes
from racing.sampler.registry import default_registry

SPECS = default_registry().specs()


def _detector(procs: dict[int, str]) -> GameDetector:
    return GameDetector(SPECS, list_processes=lambda: procs)


def test_finds_a_game_by_its_executable() -> None:
    found = _detector({1: "explorer.exe", 42: "ac2-win64-shipping.exe"}).detect()
    assert found is not None and found[0] == 42 and found[1].game_id == "acc"
    assert _detector({1: "explorer.exe"}).detect() is None


def test_both_f1_years_use_the_auto_detecting_f1_spec() -> None:
    for exe in ("f1_25.exe", "f1_26.exe"):
        found = _detector({7: exe}).detect()
        assert found is not None and found[1].game_id == "f1"


def test_running_is_false_once_the_pid_is_gone_or_reused() -> None:
    procs = {42: "le mans ultimate.exe"}
    detector = _detector(procs)
    found = detector.detect()
    assert found is not None
    assert detector.running(*found)
    procs[42] = "notepad.exe"  # the pid now belongs to something else
    assert not detector.running(*found)
    del procs[42]
    assert not detector.running(*found)


@pytest.mark.skipif(os.name != "nt", reason="process listing is Windows-only")
def test_lists_this_process() -> None:
    assert os.getpid() in running_processes()


class _Done(Exception):
    pass


def test_auto_keeps_the_first_game_until_it_exits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Each entry is what one process listing returns.
    script = [
        {},  # nothing yet
        {10: "acs.exe"},  # AC starts: detected
        {10: "acs.exe", 20: "rfactor2.exe"},  # rF2 starts too: ignored while AC runs
        {20: "rfactor2.exe"},  # AC exits
        {20: "rfactor2.exe"},  # detected again: rF2
        {},  # rF2 exits
    ]

    def lister() -> dict[int, str]:
        if not script:
            raise _Done
        return script.pop(0)

    sampled: list[str] = []

    def fake_run_live(spec: Any, cfg: Any, conn: Any, period: float, deadline: Any, still_running: Any) -> None:
        sampled.append(spec.game_id)
        while still_running():
            pass

    monkeypatch.setattr(sampler_main, "GameDetector", lambda specs: GameDetector(specs, list_processes=lister))
    monkeypatch.setattr(sampler_main, "_run_live", fake_run_live)
    monkeypatch.setattr(sampler_main.time, "sleep", lambda _s: None)
    with pytest.raises(_Done):
        sampler_main._run_auto(default_registry(), load_config(), None, tmp_path / "db", 0.05, None)  # type: ignore[arg-type]
    assert sampled == ["ac", "rf2"]


def test_auto_is_a_valid_game_id(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("sampler:\n  game_id: auto\n", encoding="utf-8")
    assert load_config(path).sampler.game_id == "auto"
