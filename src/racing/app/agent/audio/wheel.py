"""Racing wheel / joystick discovery, GUID/name matching, and Win32 button polling."""

from __future__ import annotations

import ctypes
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass


@dataclass(frozen=True)
class WheelDeviceInfo:
    """Metadata for an attached racing wheel or game controller."""

    device_index: int
    name: str
    guid: str
    usb_id: str
    num_buttons: int


@dataclass(frozen=True)
class WheelButtonPress:
    """Represents a newly detected wheel button press."""

    device: WheelDeviceInfo
    button: int


def _normalize_guid(value: str) -> str:
    return value.strip().strip("{}").lower()


def match_wheel_device(
    devices: Sequence[WheelDeviceInfo],
    selector: str | None,
) -> WheelDeviceInfo | None:
    """Resolve a connected wheel by GUID, USB VID/PID, or case-insensitive name substring."""
    if not selector or not selector.strip() or not devices:
        return None
    needle = selector.strip()
    needle_guid = _normalize_guid(needle)
    needle_lower = needle.lower()

    for dev in devices:
        if _normalize_guid(dev.guid) == needle_guid:
            return dev
    for dev in devices:
        if dev.usb_id.lower() == needle_lower:
            return dev
    for dev in devices:
        if needle_lower in _normalize_guid(dev.guid) or needle_lower in dev.usb_id.lower():
            return dev
    for dev in devices:
        if needle_lower in dev.name.lower():
            return dev
    return None


class WheelBackend(ABC):
    """Interface for enumerating racing wheels and polling their button masks."""

    @abstractmethod
    def list_devices(self) -> list[WheelDeviceInfo]:
        """Return currently attached joystick/wheel devices."""

    @abstractmethod
    def pressed_buttons(self, device_index: int) -> set[int]:
        """Return currently pressed 0-based button indices for device_index (empty if disconnected)."""


class _JOYCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("szPname", wintypes.WCHAR * 32),
        ("wXmin", wintypes.UINT),
        ("wXmax", wintypes.UINT),
        ("wYmin", wintypes.UINT),
        ("wYmax", wintypes.UINT),
        ("wZmin", wintypes.UINT),
        ("wZmax", wintypes.UINT),
        ("wNumButtons", wintypes.UINT),
        ("wPeriodMin", wintypes.UINT),
        ("wPeriodMax", wintypes.UINT),
        ("wRmin", wintypes.UINT),
        ("wRmax", wintypes.UINT),
        ("wUmin", wintypes.UINT),
        ("wUmax", wintypes.UINT),
        ("wVmin", wintypes.UINT),
        ("wVmax", wintypes.UINT),
        ("wCaps", wintypes.UINT),
        ("wMaxAxes", wintypes.UINT),
        ("wNumAxes", wintypes.UINT),
        ("wMaxButtons", wintypes.UINT),
        ("szRegKey", wintypes.WCHAR * 32),
        ("szOEMVxD", wintypes.WCHAR * 260),
    ]


class _JOYINFOEX(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("dwXpos", wintypes.DWORD),
        ("dwYpos", wintypes.DWORD),
        ("dwZpos", wintypes.DWORD),
        ("dwRpos", wintypes.DWORD),
        ("dwUpos", wintypes.DWORD),
        ("dwVpos", wintypes.DWORD),
        ("dwButtons", wintypes.DWORD),
        ("dwButtonNumber", wintypes.DWORD),
        ("dwPOV", wintypes.DWORD),
        ("dwReserved1", wintypes.DWORD),
        ("dwReserved2", wintypes.DWORD),
    ]


_JOYERR_NOERROR = 0
_JOY_RETURNBUTTONS = 0x00000080


def _lookup_oem_name(w_mid: int, w_pid: int) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    subkey = (
        r"SYSTEM\CurrentControlSet\Control\MediaProperties\PrivateProperties"
        rf"\Joystick\OEM\VID_{w_mid:04X}&PID_{w_pid:04X}"
    )
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey) as handle:
                name, _ = winreg.QueryValueEx(handle, "OEMName")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        except OSError:
            continue
    return None


class Win32WheelBackend(WheelBackend):
    """Windows multimedia joystick API (winmm.dll) wheel enumerator and button poller."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32WheelBackend is supported on Windows only")
        winmm = ctypes.WinDLL("winmm", use_last_error=True)
        winmm.joyGetNumDevs.argtypes = []
        winmm.joyGetNumDevs.restype = wintypes.UINT
        winmm.joyGetDevCapsW.argtypes = [
            ctypes.c_size_t,
            ctypes.POINTER(_JOYCAPSW),
            wintypes.UINT,
        ]
        winmm.joyGetDevCapsW.restype = wintypes.UINT
        winmm.joyGetPosEx.argtypes = [wintypes.UINT, ctypes.POINTER(_JOYINFOEX)]
        winmm.joyGetPosEx.restype = wintypes.UINT
        self._winmm = winmm

    def _is_connected(self, device_index: int) -> bool:
        info = _JOYINFOEX()
        info.dwSize = ctypes.sizeof(_JOYINFOEX)
        info.dwFlags = _JOY_RETURNBUTTONS
        return int(self._winmm.joyGetPosEx(device_index, ctypes.byref(info))) == _JOYERR_NOERROR

    def list_devices(self) -> list[WheelDeviceInfo]:
        devices: list[WheelDeviceInfo] = []
        num_slots = int(self._winmm.joyGetNumDevs())
        caps = _JOYCAPSW()
        caps_size = ctypes.sizeof(_JOYCAPSW)

        for idx in range(num_slots):
            if int(self._winmm.joyGetDevCapsW(idx, ctypes.byref(caps), caps_size)) != _JOYERR_NOERROR:
                continue
            if not self._is_connected(idx):
                continue
            w_mid = int(caps.wMid)
            w_pid = int(caps.wPid)
            oem_name = _lookup_oem_name(w_mid, w_pid)
            name = oem_name or str(caps.szPname).strip() or f"Controller {idx}"
            guid = f"{w_pid:04x}{w_mid:04x}-0000-0000-0000-504944564944"
            usb_id = f"VID_{w_mid:04X}&PID_{w_pid:04X}"
            devices.append(
                WheelDeviceInfo(
                    device_index=idx,
                    name=name,
                    guid=guid,
                    usb_id=usb_id,
                    num_buttons=int(caps.wNumButtons),
                )
            )
        return devices

    def pressed_buttons(self, device_index: int) -> set[int]:
        info = _JOYINFOEX()
        info.dwSize = ctypes.sizeof(_JOYINFOEX)
        info.dwFlags = _JOY_RETURNBUTTONS
        if int(self._winmm.joyGetPosEx(int(device_index), ctypes.byref(info))) != _JOYERR_NOERROR:
            return set()
        mask = int(info.dwButtons)
        return {bit for bit in range(32) if mask & (1 << bit)}


class WheelTrigger:
    """Monitors a wheel button resolved dynamically by GUID/name across reboots/reconnects."""

    def __init__(
        self,
        backend: WheelBackend,
        device_selector: str | None,
        button: int | None,
        *,
        reprobe_interval_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend = backend
        self.device_selector = device_selector
        self.button = int(button) if button is not None else None
        self._reprobe_interval_s = float(reprobe_interval_s)
        self._clock = clock
        self._resolved: WheelDeviceInfo | None = None
        self._last_probe_ts: float | None = None

    @property
    def resolved_device(self) -> WheelDeviceInfo | None:
        return self._resolved

    def _ensure_device(self, now: float) -> WheelDeviceInfo | None:
        if not self.device_selector or self.button is None:
            return None
        if self._resolved is not None:
            return self._resolved
        if (
            self._last_probe_ts is not None
            and (now - self._last_probe_ts) < self._reprobe_interval_s
        ):
            return None
        self._last_probe_ts = now
        self._resolved = match_wheel_device(self.backend.list_devices(), self.device_selector)
        return self._resolved

    def is_pressed(self, now_s: float | None = None) -> bool:
        """Return True if the bound wheel is attached and the bound button is currently held."""
        now = self._clock() if now_s is None else now_s
        dev = self._ensure_device(now)
        if dev is None or self.button is None:
            return False
        pressed = self.backend.pressed_buttons(dev.device_index)
        if self.button in pressed:
            return True
        # Re-verify attachment periodically if empty, in case device index shifted on reconnect
        if not pressed and (
            self._last_probe_ts is None
            or (now - self._last_probe_ts) >= self._reprobe_interval_s
        ):
            self._last_probe_ts = now
            fresh = match_wheel_device(self.backend.list_devices(), self.device_selector)
            if fresh is None:
                self._resolved = None
            elif fresh.device_index != dev.device_index:
                self._resolved = fresh
                return self.button in self.backend.pressed_buttons(fresh.device_index)
        return False
