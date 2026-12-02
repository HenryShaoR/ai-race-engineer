"""``game_id: auto``: find the supported game that is running by its process name.

The first game found is kept until its process exits; a second game started meanwhile is
ignored. Only Windows is supported (every game reads from this PC's shared memory or is
Windows-only); elsewhere nothing is ever detected.
"""

from __future__ import annotations

import ctypes
import os
from collections.abc import Callable, Iterable
from ctypes import wintypes

from racing.sampler.game_spec import GameSpec

ProcessLister = Callable[[], dict[int, str]]


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def running_processes() -> dict[int, str]:
    """pid -> lower-case executable name of every running process (empty off Windows)."""
    if os.name != "nt":
        return {}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return {}
    procs: dict[int, str] = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(_ProcessEntry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            procs[int(entry.th32ProcessID)] = entry.szExeFile.lower()
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return procs


class GameDetector:
    """Finds a running game among ``specs`` (in their order) and tells when it has exited."""

    def __init__(self, specs: Iterable[GameSpec], list_processes: ProcessLister = running_processes) -> None:
        self._specs = [spec for spec in specs if spec.process_names]
        self._list = list_processes

    def detect(self) -> tuple[int, GameSpec] | None:
        """(pid, spec) of a running game; with several running, the first spec in order wins."""
        procs = self._list()
        for spec in self._specs:
            names = {name.lower() for name in spec.process_names}
            for pid, exe in procs.items():
                if exe in names:
                    return pid, spec
        return None

    def running(self, pid: int, spec: GameSpec) -> bool:
        """Whether the game process ``pid`` still runs (a reused pid with another name does not count)."""
        exe = self._list().get(pid)
        return exe is not None and exe in {name.lower() for name in spec.process_names}
