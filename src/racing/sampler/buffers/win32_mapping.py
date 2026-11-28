"""Safe read-only access to Windows named shared-memory blocks (plan section 5.5)."""

from __future__ import annotations

import ctypes
import sys
from typing import Any

FILE_MAP_READ = 0x0004

_k32: Any = None


class MappingTooSmallError(ValueError):
    """Raised when a mapped block is smaller than the size the caller requires."""


def _kernel32() -> Any:
    """Load kernel32 once with explicit argtypes/restype (avoids 32-bit handle truncation)."""
    global _k32
    if _k32 is not None:
        return _k32
    if sys.platform != "win32":
        raise RuntimeError("Windows shared memory is only supported on Windows")
    from ctypes import wintypes

    class MemoryBasicInformation(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wintypes.DWORD),
            ("PartitionId", wintypes.WORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenFileMappingW.restype = wintypes.HANDLE
    k32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.VirtualQuery.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(MemoryBasicInformation),
        ctypes.c_size_t,
    ]
    k32.VirtualQuery.restype = ctypes.c_size_t
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.UnmapViewOfFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.MemoryBasicInformation = MemoryBasicInformation  # type: ignore[attr-defined]
    _k32 = k32
    return k32


class SharedBlock:
    """Read-only view of one named file mapping. Copies bytes out; never keeps pointers."""

    def __init__(self, name: str, *, min_size: int = 0) -> None:
        k32 = _kernel32()
        self.name = name
        self._handle = k32.OpenFileMappingW(FILE_MAP_READ, False, name)
        if not self._handle:
            raise FileNotFoundError(name)  # game not running (yet)
        self._view = k32.MapViewOfFile(self._handle, FILE_MAP_READ, 0, 0, 0)
        if not self._view:
            err = ctypes.get_last_error()
            k32.CloseHandle(self._handle)
            self._handle = None
            raise OSError(err, f"MapViewOfFile failed for {name}")
        mbi = k32.MemoryBasicInformation()
        queried = k32.VirtualQuery(self._view, ctypes.byref(mbi), ctypes.sizeof(mbi))
        self.size = int(mbi.RegionSize) if queried else 0
        if self.size <= 0 or self.size < min_size:
            self.close()
            raise MappingTooSmallError(
                f"{name}: mapping is {self.size} bytes, expected at least {min_size}"
            )

    def read(self, size: int | None = None) -> bytes:
        """Bulk-copy up to size bytes (default: whole mapping)."""
        if self._view is None:
            raise ValueError(f"{self.name}: block is closed")
        n = self.size if size is None else min(size, self.size)
        return ctypes.string_at(self._view, n)

    def close(self) -> None:
        k32 = _kernel32()
        if getattr(self, "_view", None):
            k32.UnmapViewOfFile(self._view)
            self._view = None
        if getattr(self, "_handle", None):
            k32.CloseHandle(self._handle)
            self._handle = None


class PersistentBlockReader:
    """Callable reader keeping blocks open between reads; reopens after failures."""

    def __init__(self) -> None:
        self._blocks: dict[str, SharedBlock] = {}

    def __call__(self, name: str) -> bytes | None:
        block = self._blocks.get(name)
        if block is None:
            try:
                block = SharedBlock(name)
            except FileNotFoundError:
                return None
            self._blocks[name] = block
        try:
            return block.read()
        except Exception:
            block.close()
            self._blocks.pop(name, None)
            return None

    def close(self) -> None:
        for block in self._blocks.values():
            block.close()
        self._blocks.clear()
