"""install_graceful_shutdown: Ctrl+Break behaves like Ctrl+C so cleanup paths run."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading

import pytest

from racing.common.process import install_graceful_shutdown

SIGBREAK = getattr(signal, "SIGBREAK", None)


@pytest.mark.skipif(SIGBREAK is None, reason="SIGBREAK exists only on Windows")
def test_sigbreak_raises_keyboard_interrupt() -> None:
    previous = signal.getsignal(SIGBREAK)
    try:
        assert install_graceful_shutdown() is True
        assert signal.getsignal(SIGBREAK) is signal.default_int_handler
    finally:
        signal.signal(SIGBREAK, previous)


def test_off_the_main_thread_it_does_nothing() -> None:
    results: list[bool] = []
    worker = threading.Thread(target=lambda: results.append(install_graceful_shutdown()))
    worker.start()
    worker.join()
    assert results == [False]


_PARENT = """
import os, subprocess, sys
from racing.common.process import end_children_with_this_process
assert end_children_with_this_process()
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # shares our stdout
print("started", flush=True)
os._exit(1)  # dies without stopping its child, like a closed terminal
"""


@pytest.mark.skipif(sys.platform != "win32", reason="job objects exist only on Windows")
def test_children_end_when_the_parent_dies() -> None:
    # The child holds the stdout pipe open: it reaches EOF only once the child has ended too.
    parent = subprocess.run([sys.executable, "-c", _PARENT], stdout=subprocess.PIPE, text=True, timeout=20)
    assert parent.stdout.strip() == "started"
