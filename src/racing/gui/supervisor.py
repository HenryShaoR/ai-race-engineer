"""Starts, stops and watches the sampler and agent processes, keeping their recent output.

Each child runs in its own process group (Windows ``CREATE_NEW_PROCESS_GROUP``, POSIX a new
session) so it can be stopped on its own: Ctrl+Break / SIGINT first, which every entry point
turns into ``KeyboardInterrupt`` (``racing.common.process.install_graceful_shutdown``) so it
closes its session; then terminate, then kill, each after a grace period.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import os
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import racing

logger = logging.getLogger("racing.gui.supervisor")

Publish = Callable[[dict[str, Any]], None]
_SRC_DIR = Path(racing.__file__).resolve().parents[1]


class ProcState(enum.StrEnum):
    STOPPED = "stopped"
    RUNNING = "running"
    STOPPING = "stopping"
    EXITED = "exited"
    CRASHED = "crashed"


class ProcessBusyError(RuntimeError):
    """A start/stop request that conflicts with the process's current state."""


@dataclass(frozen=True)
class LogLine:
    ts: float
    stream: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "stream": self.stream, "text": self.text}


class LogRing:
    """The last ``maxlen`` output lines, plus the lines not yet published."""

    def __init__(self, maxlen: int = 5000) -> None:
        self._lines: deque[LogLine] = deque(maxlen=maxlen)
        self._unpublished: list[LogLine] = []

    def append(self, stream: str, text: str) -> None:
        line = LogLine(time.time(), stream, text)
        self._lines.append(line)
        self._unpublished.append(line)

    def tail(self, n: int) -> list[LogLine]:
        return list(self._lines)[-max(0, n):] if n else []

    def take_unpublished(self) -> list[LogLine]:
        lines, self._unpublished = self._unpublished, []
        return lines


def child_env() -> dict[str, str]:
    """The environment for a child: unbuffered UTF-8 output, and ``racing`` importable."""
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    paths = [str(_SRC_DIR), *filter(None, env.get("PYTHONPATH", "").split(os.pathsep))]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
    return env


def _spawn_options() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _interrupt_signal() -> int:
    return signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT


class ManagedProcess:
    """One child process: its state, exit code and output."""

    def __init__(self, name: str, *, cwd: Path, publish: Publish, env: dict[str, str] | None = None,
                 grace_s: float = 5.0, terminate_grace_s: float = 2.0, log_lines: int = 5000) -> None:
        self.name = name
        self.cwd = cwd
        self.env = env if env is not None else child_env()
        self.grace_s = grace_s
        self.terminate_grace_s = terminate_grace_s
        self.logs = LogRing(log_lines)
        self.state = ProcState.STOPPED
        self.argv: list[str] = []
        self.meta: dict[str, Any] = {}
        self.pid: int | None = None
        self.exit_code: int | None = None
        self.started_at: float | None = None
        self._publish = publish
        self._proc: asyncio.subprocess.Process | None = None
        self._watch: asyncio.Task[None] | None = None
        self._stop_requested = False

    @property
    def running(self) -> bool:
        return self.state in (ProcState.RUNNING, ProcState.STOPPING)

    def info(self) -> dict[str, Any]:
        return {"name": self.name, "state": self.state.value, "pid": self.pid, "exit_code": self.exit_code,
                "started_at": self.started_at, "argv": self.argv, **self.meta}

    def _set_state(self, state: ProcState) -> None:
        self.state = state
        self._publish({"t": "proc", "proc": self.info()})

    async def start(self, argv: list[str], **meta: Any) -> None:
        if self.running:
            raise ProcessBusyError(f"{self.name} is already running")
        self.argv, self.meta, self.exit_code, self._stop_requested = list(argv), dict(meta), None, False
        self.logs.append("gui", f"$ {' '.join(argv)}")
        self._proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(self.cwd), env=self.env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **_spawn_options(),
        )
        self.pid, self.started_at = self._proc.pid, time.time()
        self._set_state(ProcState.RUNNING)
        self._watch = asyncio.create_task(self._watch_process(self._proc), name=f"watch-{self.name}")

    async def _read_stream(self, stream: asyncio.StreamReader | None, label: str) -> None:
        if stream is None:
            return
        while line := await stream.readline():
            self.logs.append(label, line.decode("utf-8", errors="replace").rstrip("\r\n"))

    async def _watch_process(self, proc: asyncio.subprocess.Process) -> None:
        await asyncio.gather(self._read_stream(proc.stdout, "stdout"), self._read_stream(proc.stderr, "stderr"))
        code = await proc.wait()
        self.exit_code = code
        self.logs.append("gui", f"{self.name} exited with code {code}")
        clean = code == 0 or self._stop_requested
        self._set_state(ProcState.EXITED if clean else ProcState.CRASHED)

    async def wait(self) -> int | None:
        """Wait until the process has exited and its output is read; its exit code (None if never started)."""
        if self._watch is not None:
            await self._watch
        return self.exit_code

    async def stop(self) -> None:
        """Interrupt, then terminate, then kill; returns once the process has exited."""
        proc, watch = self._proc, self._watch
        if proc is None or watch is None or not self.running:
            return
        self._stop_requested = True
        self._set_state(ProcState.STOPPING)
        steps: list[tuple[Callable[[], None], float]] = [
            (lambda: proc.send_signal(_interrupt_signal()), self.grace_s),
            (proc.terminate, self.terminate_grace_s),
            (proc.kill, self.terminate_grace_s),
        ]
        for action, wait_s in steps:
            try:
                action()
            except ProcessLookupError:
                break
            try:
                await asyncio.wait_for(asyncio.shield(watch), timeout=wait_s)
                return
            except TimeoutError:
                self.logs.append("gui", f"{self.name} still running after {wait_s:.0f}s; escalating")
        await watch


class Supervisor:
    """The sampler and agent children, and how their command lines are built."""

    NAMES = ("sampler", "agent")

    def __init__(self, *, python_exe: str, cwd: Path, publish: Publish, **process_options: Any) -> None:
        self.python_exe = python_exe
        self._publish = publish
        self.procs = {name: ManagedProcess(name, cwd=cwd, publish=publish, **process_options) for name in self.NAMES}

    def get(self, name: str) -> ManagedProcess:
        try:
            return self.procs[name]
        except KeyError:
            raise KeyError(f"Unknown process '{name}'; expected one of {list(self.NAMES)}") from None

    def any_running(self) -> bool:
        return any(proc.running for proc in self.procs.values())

    def sampler_argv(self, db: Path, replay: Path | None = None, speed: float = 1.0) -> list[str]:
        argv = [self.python_exe, "-m", "racing.sampler.main", "--db", str(db)]
        if replay is not None:
            argv += ["--replay", str(replay), "--speed", f"{speed:g}", "--wall-clock"]
        return argv

    def agent_argv(self, db: Path, *, fake: bool = False) -> list[str]:
        argv = [self.python_exe, "-m", "racing.cli.harness", "--db", str(db), "agent"]
        return argv + ["--fake"] if fake else argv

    async def restart(self, name: str) -> None:
        proc = self.get(name)
        if not proc.argv:
            raise ProcessBusyError(f"{name} has not been started yet")
        await proc.stop()
        await proc.start(proc.argv, **proc.meta)

    def flush_logs(self) -> None:
        """Publish each process's new output lines as one message."""
        for proc in self.procs.values():
            lines = proc.logs.take_unpublished()
            if lines:
                self._publish({"t": "log", "proc": proc.name, "lines": [line.to_dict() for line in lines]})

    async def shutdown(self) -> None:
        """Stop the agent first (it reads what the sampler writes), then the sampler."""
        for name in ("agent", "sampler"):
            await self.procs[name].stop()
