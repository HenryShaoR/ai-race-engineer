"""ManagedProcess against real child processes: output, states, graceful stop and escalation."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from racing.gui.supervisor import LogRing, ManagedProcess, ProcessBusyError, ProcState, Supervisor

# A child that stops cleanly on Ctrl+Break / SIGINT, the way the sampler and agent do.
GRACEFUL = """
import sys, time
from racing.common.process import install_graceful_shutdown
install_graceful_shutdown()
print("ready", flush=True)
try:
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    print("closed cleanly", flush=True)
"""
# A child that ignores the interrupt, so stop() must escalate.
STUBBORN = """
import signal, time
for name in ("SIGBREAK", "SIGINT"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_IGN)
print("ready", flush=True)
while True:
    time.sleep(0.05)
"""


def _process(tmp_path: Path, published: list, **options) -> ManagedProcess:
    return ManagedProcess("sampler", cwd=tmp_path, publish=published.append, **options)


async def _wait_for_line(proc: ManagedProcess, text: str, timeout: float = 10.0) -> None:
    async def _poll() -> None:
        while not any(line.text == text for line in proc.logs.tail(100)):
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_poll(), timeout)


def test_log_ring_keeps_the_tail_and_hands_out_new_lines_once() -> None:
    ring = LogRing(maxlen=3)
    for i in range(5):
        ring.append("stdout", f"line {i}")
    assert [line.text for line in ring.tail(10)] == ["line 2", "line 3", "line 4"]
    assert len(ring.take_unpublished()) == 5
    assert ring.take_unpublished() == []


def test_graceful_stop_lets_the_child_clean_up(tmp_path: Path) -> None:
    published: list = []

    async def scenario() -> ManagedProcess:
        proc = _process(tmp_path, published)
        await proc.start([sys.executable, "-c", GRACEFUL], db_profile="live")
        assert proc.state is ProcState.RUNNING and proc.pid
        await _wait_for_line(proc, "ready")
        with pytest.raises(ProcessBusyError):
            await proc.start([sys.executable, "-c", GRACEFUL])
        await proc.stop()
        return proc

    proc = asyncio.run(scenario())
    assert proc.state is ProcState.EXITED
    texts = [line.text for line in proc.logs.tail(100)]
    assert "closed cleanly" in texts
    states = [msg["proc"]["state"] for msg in published if msg["t"] == "proc"]
    assert states == ["running", "stopping", "exited"]
    assert published[-1]["proc"]["db_profile"] == "live"


def test_stop_escalates_when_the_child_ignores_the_interrupt(tmp_path: Path) -> None:
    async def scenario() -> ManagedProcess:
        proc = _process(tmp_path, [], grace_s=0.5, terminate_grace_s=2.0)
        await proc.start([sys.executable, "-c", STUBBORN])
        await _wait_for_line(proc, "ready")
        await proc.stop()
        return proc

    proc = asyncio.run(scenario())
    assert proc.state is ProcState.EXITED  # stopped on request, so not a crash
    assert any("escalating" in line.text for line in proc.logs.tail(100))


def test_a_failing_child_is_reported_as_crashed(tmp_path: Path) -> None:
    async def scenario() -> ManagedProcess:
        proc = _process(tmp_path, [])
        await proc.start([sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"])
        await asyncio.wait_for(proc.wait(), 10)
        return proc

    proc = asyncio.run(scenario())
    assert proc.state is ProcState.CRASHED and proc.exit_code == 3
    assert ("stderr", "boom") in [(line.stream, line.text) for line in proc.logs.tail(100)]


def test_command_lines(tmp_path: Path) -> None:
    sup = Supervisor(python_exe="py", cwd=tmp_path, publish=lambda msg: None)
    db = tmp_path / "x.db"
    assert sup.sampler_argv(db) == ["py", "-m", "racing.sampler.main", "--db", str(db)]
    assert sup.sampler_argv(db, replay=Path("r.rec"), speed=4) == [
        "py", "-m", "racing.sampler.main", "--db", str(db), "--replay", "r.rec", "--speed", "4", "--wall-clock"]
    assert sup.agent_argv(db, fake=True) == ["py", "-m", "racing.cli.harness", "--db", str(db), "agent", "--fake"]
    with pytest.raises(KeyError):
        sup.get("nope")
