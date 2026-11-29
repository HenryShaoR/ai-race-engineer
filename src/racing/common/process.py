"""Process-level helpers shared by the sampler and app entry points."""

from __future__ import annotations

import signal


def install_graceful_shutdown() -> bool:
    """Make Ctrl+Break (Windows) stop the process the way Ctrl+C does.

    A supervisor (the GUI) starts each process in its own process group and stops it with
    ``CTRL_BREAK_EVENT``, the only console signal that can be sent to such a group. By default
    that kills the process outright; mapping it to ``KeyboardInterrupt`` lets the existing
    ``except KeyboardInterrupt``/``finally`` paths close the session and write the heartbeat.
    Returns True when a handler was installed: False where SIGBREAK does not exist, or when
    called off the main thread (signal handlers can only be set there).
    """
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is None:
        return False
    try:
        signal.signal(sigbreak, signal.default_int_handler)
    except ValueError:
        return False
    return True
