"""Layering contracts, checked by walking the source's imports and comparisons.

A contract the code does not meet yet is marked ``xfail(strict=True)``: the refactor stage
that fixes it must remove the marker, and the contract then guards against regressions.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

import pytest

from tests.support.paths import REPO_ROOT

SRC = REPO_ROOT / "src"
GAME_IDS = frozenset({"f1", "f1_25", "f1_26", "ac", "acc", "rf2", "lmu", "ams2"})
# Where game-specific knowledge is allowed to live.
GAME_AWARE = (
    "racing/sampler/decoders/maps/",
    "racing/sampler/games/",
    "racing/sampler/registry.py",
    "racing/common/games.py",
    "racing/common/game_rules.py",
    "racing/devtools/",
)


@dataclass(frozen=True)
class Module:
    path: str  # relative to src/, e.g. racing/app/main.py
    name: str  # dotted, e.g. racing.app.main
    tree: ast.Module

    def imports(self) -> list[tuple[int, str]]:
        out = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                out += [(node.lineno, a.name) for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                out.append((node.lineno, node.module))
                out += [(node.lineno, f"{node.module}.{a.name}") for a in node.names]
        return out


def _modules() -> list[Module]:
    mods = []
    for path in sorted((SRC / "racing").rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        name = rel[: -len(".py")].replace("/", ".").removesuffix(".__init__")
        mods.append(Module(rel, name, ast.parse(path.read_text(encoding="utf-8"))))
    return mods


MODULES = _modules()


def _violations(source_prefix: str, forbidden_prefix: str, allowed: tuple[str, ...] = ()) -> list[str]:
    found = []
    for mod in MODULES:
        if not mod.name.startswith(source_prefix):
            continue
        for line, target in mod.imports():
            if target.startswith(forbidden_prefix) and not target.startswith(allowed):
                found.append(f"{mod.path}:{line} imports {target}")
    return sorted(set(found))


@pytest.mark.xfail(strict=True, reason="the ACC broadcast buffer imports the protocol from decoders (Stage 4)")
def test_buffers_do_not_import_decoders() -> None:
    assert _violations("racing.sampler.buffers", "racing.sampler.decoders") == []


def test_sampler_does_not_import_app() -> None:
    assert _violations("racing.sampler", "racing.app") == []


def test_common_imports_neither_process() -> None:
    assert _violations("racing.common", "racing.sampler") + _violations("racing.common", "racing.app") == []


@pytest.mark.xfail(strict=True, reason="app/main.py replays through the sampler (Stage 8)")
def test_app_does_not_import_sampler() -> None:
    assert _violations("racing.app", "racing.sampler") == []


def test_agent_uses_only_the_harness_interface() -> None:
    allowed = {"racing.app.harness"}
    found = []
    for mod in MODULES:
        if not mod.name.startswith("racing.app.agent"):
            continue
        for node in ast.walk(mod.tree):
            targets = []
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                targets = [node.module]
            elif isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            found += [
                f"{mod.path}:{node.lineno} imports {m}"
                for m in targets
                if m.startswith("racing.app.harness") and m not in allowed
            ]
    assert found == []


def _game_id_comparisons(mod: Module) -> list[str]:
    found = []
    for node in ast.walk(mod.tree):
        if not isinstance(node, ast.Compare):
            continue
        for operand in [node.left, *node.comparators]:
            values = []
            if isinstance(operand, ast.Constant):
                values = [operand.value]
            elif isinstance(operand, (ast.Tuple, ast.Set, ast.List)):
                values = [e.value for e in operand.elts if isinstance(e, ast.Constant)]
            hits = [v for v in values if isinstance(v, str) and v in GAME_IDS]
            if hits:
                found.append(f"{mod.path}:{node.lineno} compares against {hits}")
    return found


@pytest.mark.xfail(strict=True, reason="harness.py and sampler/main.py branch on game ids (Stage 3)")
def test_game_ids_are_compared_only_in_game_aware_modules() -> None:
    found = []
    for mod in MODULES:
        if not mod.path.startswith(GAME_AWARE):
            found += _game_id_comparisons(mod)
    assert found == []
