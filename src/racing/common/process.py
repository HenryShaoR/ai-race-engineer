"""Process-level helpers shared by the sampler and app entry points."""

from __future__ import annotations

import signal
import sys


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


def end_children_with_this_process() -> bool:
    """Make every process this one starts from now on end when this one ends, however it ends.

    A supervisor stops its children itself on a clean exit; this covers the rest (the terminal is
    closed, the process is killed or crashes), which would otherwise leave them running unseen: a
    second engineer talking over the new one. Windows only: this process joins a job object that
    kills its members when its last handle closes, and only this process holds that handle.
    Children (and theirs) join the job when they start. Returns True when it is in place.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    class _Limits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Limits), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return False
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                          ctypes.byref(limits), ctypes.sizeof(limits))
    if not ok or not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        kernel32.CloseHandle(job)
        return False
    global _job_handle
    _job_handle = job  # kept open for the life of the process; the OS closes it on exit
    return True


_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_job_handle: int | None = None
