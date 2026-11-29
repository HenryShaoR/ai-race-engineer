"""Help text read from config.example.yaml's comments."""

from __future__ import annotations

from pathlib import Path

from racing.common.config_schema import config_schema
from racing.gui.config_help import example_help
from tests.support.paths import REPO_ROOT


def test_comments_above_and_after_a_key_become_its_help(tmp_path: Path) -> None:
    example = tmp_path / "config.example.yaml"
    example.write_text(
        "# Top comment, separated by a blank line\n\n"
        "sampler:\n"
        "  # Which game\n"
        "  # (see the docs)\n"
        "  game_id: f1\n"
        "  tick_hz: 20.0  # samples per second\n"
        "  shm:\n"
        "    stall_s: 2.0\n",
        encoding="utf-8",
    )
    assert example_help(example) == {
        "sampler.game_id": "Which game (see the docs)",
        "sampler.tick_hz": "samples per second",
    }


def test_the_real_example_documents_most_keys() -> None:
    help_by_key = example_help(REPO_ROOT / "config.example.yaml")
    assert "UDP listen port" in help_by_key["sampler.games.f1.udp.port"]
    assert help_by_key["gui.allow_remote"]

    def leaves(node: dict, prefix: str = "") -> list[str]:
        out: list[str] = []
        for name, child in node["fields"].items():
            out += leaves(child, f"{prefix}{name}.") if child["type"] == "object" else [f"{prefix}{name}"]
        return out

    keys = leaves(config_schema())
    documented = [k for k in keys if k in help_by_key]
    assert len(documented) >= 0.5 * len(keys)  # the rest are explained by their section's comment
