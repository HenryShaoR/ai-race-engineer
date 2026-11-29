"""install_graceful_shutdown: Ctrl+Break behaves like Ctrl+C so cleanup paths run."""

from __future__ import annotations

import signal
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
