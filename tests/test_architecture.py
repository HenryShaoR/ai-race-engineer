"""Layering contracts, checked by walking the source's imports and comparisons.

A contract the code does not meet yet is marked ``xfail(strict=True)``: the refactor stage
that fixes it must remove the marker, and the contract then guards against regressions.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from tests.support.paths import REPO_ROOT

SRC = REPO_ROOT / "src"
GAME_IDS = frozenset({"f1", "f1_25", "f1_26", "ac", "acc", "rf2", "lmu", "ams2"})
# Where game-specific knowledge is allowed to live.
GAME_AWARE = (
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


def test_buffers_do_not_import_decoders() -> None:
    assert _violations("racing.sampler.buffers", "racing.sampler.decoders") == []
    assert _violations("racing.sampler.buffers", "racing.sampler.games") == []


def test_decoder_framework_does_not_import_games() -> None:
    assert _violations("racing.sampler.decoders", "racing.sampler.games") == []


def test_sampler_does_not_import_app() -> None:
    assert _violations("racing.sampler", "racing.app") == []


def test_common_imports_neither_process() -> None:
    assert _violations("racing.common", "racing.sampler") + _violations("racing.common", "racing.app") == []


def test_app_does_not_import_sampler() -> None:
    assert _violations("racing.app", "racing.sampler") == []


def test_gui_reaches_processes_only_through_the_database() -> None:
    """The GUI starts the sampler and agent as subprocesses and reads the DB through the harness."""
    found = []
    for forbidden in ("racing.sampler", "racing.cli", "racing.devtools", "racing.app.agent"):
        found += _violations("racing.gui", forbidden)
    assert found == []


def test_nothing_imports_the_gui() -> None:
    found = [
        f"{mod.path}:{line} imports {target}"
        for mod in MODULES
        if not mod.name.startswith("racing.gui")
        for line, target in mod.imports()
        if target.startswith("racing.gui")
    ]
    assert found == []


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


def test_game_ids_are_compared_only_in_game_aware_modules() -> None:
    found = []
    for mod in MODULES:
        if not mod.path.startswith(GAME_AWARE):
            found += _game_id_comparisons(mod)
    assert found == []


# Underscore names that belong to a protocol, not to another object's internals.
_PROTOCOL_UNDERSCORE_NAMES = frozenset({
    "_fields_", "_pack_",  # ctypes structures
    "_replace", "_asdict", "_make", "_fields", "_field_defaults",  # named tuples
    "_exit",  # os._exit
})


def _is_self(owner: ast.expr) -> bool:
    if isinstance(owner, ast.Name) and owner.id in ("self", "cls"):
        return True
    return isinstance(owner, ast.Call) and isinstance(owner.func, ast.Name) and owner.func.id == "super"


def _private_by_name(node: ast.AST) -> str | None:
    """``getattr(x, "_name")`` (or setattr/hasattr/delattr) on another object."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "setattr", "hasattr", "delattr") and len(node.args) >= 2):
        return None
    owner, name = node.args[0], node.args[1]
    if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
        return None
    attr = name.value
    if not attr.startswith("_") or attr.startswith("__") or attr in _PROTOCOL_UNDERSCORE_NAMES or _is_self(owner):
        return None
    return ast.unparse(node)


def _private_access(tree: ast.Module) -> list[tuple[int, str]]:
    """``x._name`` (or ``getattr(x, "_name")``) where ``x`` is not ``self``, ``cls`` or ``super()``."""
    found = []
    for node in ast.walk(tree):
        if (by_name := _private_by_name(node)) is not None:
            found.append((node.lineno, by_name))
            continue
        if not isinstance(node, ast.Attribute):
            continue
        attr = node.attr
        if not attr.startswith("_") or attr.startswith("__") or attr in _PROTOCOL_UNDERSCORE_NAMES:
            continue
        if _is_self(node.value):
            continue
        found.append((node.lineno, ast.unparse(node)))
    return found


def test_no_object_reads_another_objects_private_attributes() -> None:
    """CLAUDE.md "Talk through public interfaces": in src/ and in tests alike."""
    found = [f"{mod.path}:{line} {expr}" for mod in MODULES for line, expr in _private_access(mod.tree)]
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += [f"{path.relative_to(REPO_ROOT).as_posix()}:{line} {expr}" for line, expr in _private_access(tree)]
    assert found == []


def test_modules_import_no_private_names() -> None:
    """A helper another module needs is part of its module's interface: it has a public name."""
    found = []
    for mod in MODULES:
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("racing"):
                found += [f"{mod.path}:{node.lineno} imports {node.module}.{a.name}"
                          for a in node.names if a.name.startswith("_") and not a.name.startswith("__")]
    assert found == []


def test_tests_import_no_private_names() -> None:
    """Tests use public names, and never import from another test module."""
    found = []
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not node.module or node.level != 0:
                continue
            if node.module.startswith("tests.") and not node.module.startswith("tests.support"):
                found.append(f"{rel}:{node.lineno} imports test module {node.module}")
            if node.module.startswith(("racing", "tests")):
                found += [f"{rel}:{node.lineno} imports {node.module}.{a.name}"
                          for a in node.names if a.name.startswith("_") and not a.name.startswith("__")]
    assert found == []
