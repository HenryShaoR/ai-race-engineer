"""Running a one-shot CLI command (``racing-ptt devices`` / ``bind``) and reading its JSON output.

The GUI never imports the audio code: like the sampler and agent, these run as subprocesses.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from racing.gui.supervisor import child_env

PTT_MODULE = "racing.app.agent.audio.cli"


class ToolError(RuntimeError):
    """The command failed; the message is what it reported (or that it timed out)."""


def _last_error_line(stderr: bytes) -> str:
    lines = [line.strip() for line in stderr.decode("utf-8", errors="replace").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("Error:"):
            return line.removeprefix("Error:").strip()
    return lines[-1] if lines else "the command failed without a message"


async def run_json(argv: list[str], *, cwd: Path, timeout_s: float) -> Any:
    """Run ``argv`` in ``cwd`` and return its stdout parsed as JSON."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=child_env(), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ToolError(f"timed out after {timeout_s:.0f}s") from None
    if proc.returncode != 0:
        raise ToolError(_last_error_line(err))
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise ToolError("the command did not print JSON") from None
