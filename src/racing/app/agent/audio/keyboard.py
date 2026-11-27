"""Global keyboard hotkey mapping and Win32 GetAsyncKeyState backend."""

from __future__ import annotations

from abc import ABC, abstractmethod
import ctypes
import sys

_CANONICAL_VK: dict[str, int] = {
    # Mouse side buttons (useful fallback triggers)
    "MOUSE4": 0x05,
    "MOUSE5": 0x06,
    # Control / navigation keys
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "PAUSE": 0x13,
    "CAPS_LOCK": 0x14,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "PAGE_UP": 0x21,
    "PAGE_DOWN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "PRINT_SCREEN": 0x2C,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    # Digits 0-9
    **{str(d): 0x30 + d for d in range(10)},
    # Letters A-Z
    **{chr(ord("A") + i): 0x41 + i for i in range(26)},
    # Numpad 0-9 and operators
    **{f"NUMPAD_{d}": 0x60 + d for d in range(10)},
    "NUMPAD_MULTIPLY": 0x6A,
    "NUMPAD_ADD": 0x6B,
    "NUMPAD_SUBTRACT": 0x6D,
    "NUMPAD_DECIMAL": 0x6E,
    "NUMPAD_DIVIDE": 0x6F,
    # Function keys F1-F24
    **{f"F{n}": 0x70 + (n - 1) for n in range(1, 25)},
    "SCROLL_LOCK": 0x91,
    # Left/right modifiers (preferred over generic VK_SHIFT/CONTROL/MENU for scanning)
    "LEFT_SHIFT": 0xA0,
    "RIGHT_SHIFT": 0xA1,
    "LEFT_CTRL": 0xA2,
    "RIGHT_CTRL": 0xA3,
    "LEFT_ALT": 0xA4,
    "RIGHT_ALT": 0xA5,
    # Standard US OEM punctuation keys
    "SEMICOLON": 0xBA,
    "EQUALS": 0xBB,
    "COMMA": 0xBC,
    "MINUS": 0xBD,
    "PERIOD": 0xBE,
    "SLASH": 0xBF,
    "GRAVE": 0xC0,
    "LEFT_BRACKET": 0xDB,
    "BACKSLASH": 0xDC,
    "RIGHT_BRACKET": 0xDD,
    "APOSTROPHE": 0xDE,
}

_KEY_ALIASES: dict[str, str] = {
    "ESC": "ESCAPE",
    "RETURN": "ENTER",
    "SPACEBAR": "SPACE",
    "PGUP": "PAGE_UP",
    "PGDN": "PAGE_DOWN",
    "INS": "INSERT",
    "DEL": "DELETE",
    "PRTSC": "PRINT_SCREEN",
    "CAPSLOCK": "CAPS_LOCK",
    "SCROLLLOCK": "SCROLL_LOCK",
    "LSHIFT": "LEFT_SHIFT",
    "RSHIFT": "RIGHT_SHIFT",
    "SHIFT": "LEFT_SHIFT",
    "LCTRL": "LEFT_CTRL",
    "RCTRL": "RIGHT_CTRL",
    "CTRL": "LEFT_CTRL",
    "CONTROL": "LEFT_CTRL",
    "LALT": "LEFT_ALT",
    "RALT": "RIGHT_ALT",
    "ALT": "LEFT_ALT",
    "BACKTICK": "GRAVE",
    "TILDE": "GRAVE",
    "`": "GRAVE",
    "-": "MINUS",
    "=": "EQUALS",
    "[": "LEFT_BRACKET",
    "]": "RIGHT_BRACKET",
    "\\": "BACKSLASH",
    ";": "SEMICOLON",
    "'": "APOSTROPHE",
    ",": "COMMA",
    ".": "PERIOD",
    "/": "SLASH",
    "XBUTTON1": "MOUSE4",
    "XBUTTON2": "MOUSE5",
    **{f"NUMPAD{d}": f"NUMPAD_{d}" for d in range(10)},
}

_VK_TO_NAME: dict[int, str] = {vk: name for name, vk in _CANONICAL_VK.items()}


def normalize_key_name(name: str) -> str:
    """Normalize a user-supplied key name to its canonical uppercase identifier."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Key name must be a non-empty string")
    stripped = name.strip()
    if stripped in _KEY_ALIASES:
        return _KEY_ALIASES[stripped]
    token = stripped.upper().replace(" ", "_").replace("-", "_")
    canonical = _KEY_ALIASES.get(token, token)
    if canonical not in _CANONICAL_VK:
        raise ValueError(f"Unsupported key binding: '{name}'")
    return canonical


def key_name_to_vk(name: str) -> int:
    """Convert a key name or alias into a Win32 Virtual-Key code."""
    return _CANONICAL_VK[normalize_key_name(name)]


def vk_to_key_name(vk: int) -> str | None:
    """Return canonical key name for a Win32 Virtual-Key code, or None if unmapped."""
    return _VK_TO_NAME.get(int(vk))


def list_supported_keys() -> list[str]:
    """Return all canonical bindable key names."""
    return list(_CANONICAL_VK.keys())


class KeyboardBackend(ABC):
    """Interface for polling global keyboard state."""

    @abstractmethod
    def is_key_down(self, vk: int) -> bool:
        """Return True if the specified Virtual-Key is currently held down."""

    @abstractmethod
    def pressed_vks(self) -> set[int]:
        """Return the set of currently held bindable Virtual-Key codes."""


class Win32KeyboardBackend(KeyboardBackend):
    """Global keyboard polling via user32.GetAsyncKeyState (works while games have focus)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32KeyboardBackend is supported on Windows only")
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        self._get_async_key_state = user32.GetAsyncKeyState

    def is_key_down(self, vk: int) -> bool:
        state = int(self._get_async_key_state(int(vk)))
        return bool(state & 0x8000)

    def pressed_vks(self) -> set[int]:
        pressed: set[int] = set()
        for vk in _CANONICAL_VK.values():
            if self.is_key_down(vk):
                pressed.add(vk)
        return pressed


class KeyboardTrigger:
    """Monitors a configured global keyboard key binding."""

    def __init__(self, backend: KeyboardBackend, key_binding: str) -> None:
        self.backend = backend
        self.key_name = normalize_key_name(key_binding)
        self.vk = key_name_to_vk(self.key_name)

    def is_pressed(self) -> bool:
        """Return True while the bound key is held."""
        return self.backend.is_key_down(self.vk)
