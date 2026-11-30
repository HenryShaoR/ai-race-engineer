"""Help text for each config key, taken from the comments in config.example.yaml.

The example file is where every key is documented; reading the comments back keeps the editor
in step with it. A comment block directly above a key (no blank line between), plus any
comment at the end of the key's line, becomes that key's help.
"""

from __future__ import annotations

import re
from pathlib import Path

_KEY = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*):(?P<rest>.*)$")


def _inline_comment(rest: str) -> str | None:
    # A '#' preceded by whitespace starts a comment (values here never contain " #").
    match = re.search(r"\s#\s?(.*)$", rest)
    return match.group(1).strip() if match else None


def example_help(path: Path) -> dict[str, str]:
    """Dotted key -> help text."""
    if not path.is_file():
        return {}
    help_by_key: dict[str, str] = {}
    stack: list[tuple[int, str]] = []
    pending: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            pending = []
            continue
        if stripped.startswith("#"):
            pending.append(stripped.lstrip("#").strip())
            continue
        match = _KEY.match(line)
        if match is None:
            pending = []
            continue
        indent = len(match["indent"])
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, match["key"]))
        texts = [*pending]
        inline = _inline_comment(match["rest"])
        if inline:
            texts.append(inline)
        if texts:
            help_by_key[".".join(key for _, key in stack)] = " ".join(texts)
        pending = []
    return help_by_key
