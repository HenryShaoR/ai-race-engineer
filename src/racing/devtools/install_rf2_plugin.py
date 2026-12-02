"""Install and enable the rF2 Shared Memory Map Plugin (rFactor 2, optionally LMU).

rFactor 2 only exposes telemetry to in-process plugins. TheIronWolf's
``rFactor2SharedMemoryMapPlugin64.dll`` copies it into the ``$rFactor2SMMP_*$`` shared-memory
blocks the sampler reads. LMU has its own built-in export (``LMU_Data``) and only needs the
plugin as a fallback.

    python -m racing.devtools.install_rf2_plugin --dll path\\to\\rf2_sm_tools_3.7.15.1.zip
    python -m racing.devtools.install_rf2_plugin            # DLL already in Bin64\\Plugins: just enable
    python -m racing.devtools.install_rf2_plugin --check    # report status, change nothing

``--dll`` takes the DLL itself or the author's zip. Get it from the link in
https://github.com/TheIronWolfModding/rF2SharedMemoryMapPlugin#download, or copy it from an app
that ships it (Crew Chief, SimHub, wheel software).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from racing.devtools.install_ac_app import default_steam_roots, library_folders

DLL_NAME = "rFactor2SharedMemoryMapPlugin64.dll"
ENABLED_KEY = " Enabled"  # rF2's own spelling, leading space included
DOWNLOAD_HINT = (
    "Get the DLL from the download link in "
    "https://github.com/TheIronWolfModding/rF2SharedMemoryMapPlugin#download "
    "(rf2_sm_tools_<version>.zip) and pass it with --dll (the zip or the DLL)."
)


@dataclass(frozen=True)
class GameTarget:
    game_id: str
    folder: str
    plugins_dir: str  # relative to the install folder
    processes: tuple[str, ...]


TARGETS = {
    "rf2": GameTarget("rf2", "rFactor 2", "Bin64/Plugins",
                      ("rFactor2.exe", "rFactor2 Mod Mgr.exe", "rFactor2 Dedicated.exe")),
    "lmu": GameTarget("lmu", "Le Mans Ultimate", "Plugins", ("Le Mans Ultimate.exe", "LMU.exe")),
}
CONFIG_PATH = Path("UserData") / "player" / "CustomPluginVariables.JSON"


class InstallError(RuntimeError):
    """A problem the user must fix; the message says how."""


def find_install(target: GameTarget, steam_roots: list[Path] | None = None) -> Path | None:
    for root in steam_roots if steam_roots is not None else default_steam_roots():
        for lib in library_folders(root):
            candidate = lib / "steamapps" / "common" / target.folder
            if candidate.is_dir():
                return candidate
    return None


def running_processes() -> set[str]:
    """Lower-cased image names of running processes (Windows ``tasklist``)."""
    if sys.platform != "win32":
        return set()
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                         errors="replace", check=False).stdout
    return {line.split('","', 1)[0].strip('"').lower() for line in out.splitlines() if line}


def file_version(path: Path) -> str | None:
    """Windows file version (e.g. ``3.7.15.1``), or None when unavailable."""
    if sys.platform != "win32" or not path.is_file():
        return None
    import ctypes
    from ctypes import wintypes

    ver = ctypes.WinDLL("version")
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.GetFileVersionInfoW.restype = wintypes.BOOL
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]
    ver.VerQueryValueW.restype = wintypes.BOOL
    size = ver.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
        return None
    ptr, length = ctypes.c_void_p(), wintypes.UINT()
    if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) or not ptr.value:
        return None
    # VS_FIXEDFILEINFO: dwFileVersionMS at +8, dwFileVersionLS at +12
    ms, ls = ctypes.cast(ptr.value + 8, ctypes.POINTER(wintypes.DWORD * 2)).contents
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def extract_dll(source: Path, workdir: Path) -> Path:
    """Return a path to the 64-bit DLL, taking it out of the author's zip if needed."""
    if not source.is_file():
        raise InstallError(f"{source} not found. {DOWNLOAD_HINT}")
    if source.suffix.lower() == ".dll":
        if source.name.lower() != DLL_NAME.lower():
            raise InstallError(f"{source.name} is not {DLL_NAME} (the 64-bit plugin)")
        return source
    if not zipfile.is_zipfile(source):
        raise InstallError(f"{source} is neither {DLL_NAME} nor a zip containing it")
    with zipfile.ZipFile(source) as zf:
        members = [m for m in zf.namelist() if Path(m).name.lower() == DLL_NAME.lower()]
        if not members:
            raise InstallError(f"{source.name} does not contain {DLL_NAME}")
        target = workdir / DLL_NAME
        with zf.open(sorted(members, key=len)[0]) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return target


def plugin_enabled(config: Path) -> bool | None:
    """True/False from the plugin's entry, None when the file or entry is missing."""
    if not config.is_file():
        return None
    try:
        data = json.loads(config.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):  # LMU writes `null` when no plugin is configured
        return None
    entry = data.get(DLL_NAME)
    return None if not isinstance(entry, dict) else bool(entry.get(ENABLED_KEY))


def enable_in_config(config: Path, *, now: Callable[[], float] = time.time) -> Path | None:
    """Set the plugin's ``" Enabled"`` to 1, keeping other entries. Returns the backup path."""
    backup = None
    data: dict = {}
    if config.is_file():
        text = config.read_text(encoding="utf-8-sig")
        try:
            data = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise InstallError(f"{config} is not valid JSON ({exc}); fix or delete it, then re-run") from exc
        if data is None:  # LMU writes `null` when no plugin is configured
            data = {}
        if not isinstance(data, dict):
            raise InstallError(f"{config} does not hold a JSON object; fix or delete it, then re-run")
        entry = data.get(DLL_NAME)
        if isinstance(entry, dict) and entry.get(ENABLED_KEY) == 1:
            return None  # already enabled: leave the file untouched
        backup = config.with_name(config.name + ".bak")
        if backup.exists():
            backup = config.with_name(f"{config.name}.{time.strftime('%Y%m%d_%H%M%S', time.localtime(now()))}.bak")
        shutil.copy2(config, backup)
    entry = data.get(DLL_NAME)
    entry = dict(entry) if isinstance(entry, dict) else {}
    entry[ENABLED_KEY] = 1
    data[DLL_NAME] = entry
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return backup


@dataclass
class InstallResult:
    install: Path
    dll_path: Path
    copied: bool
    old_version: str | None
    new_version: str | None
    config: Path
    backup: Path | None


def install(
    target: GameTarget,
    game_path: Path,
    dll_source: Path | None,
    *,
    processes: Callable[[], set[str]] = running_processes,
    version_of: Callable[[Path], str | None] = file_version,
) -> InstallResult:
    plugins = game_path / target.plugins_dir
    if not plugins.parent.is_dir():
        raise InstallError(f"{game_path} does not look like a {target.folder} install "
                           f"(no {plugins.parent.relative_to(game_path)})")
    running = sorted(p for p in target.processes if p.lower() in processes())
    if running:
        raise InstallError(f"{', '.join(running)} is running. Quit the game first: it rewrites "
                           f"{CONFIG_PATH} on exit and would undo the change.")
    installed = plugins / DLL_NAME
    old_version = version_of(installed) if installed.is_file() else None
    copied = False
    if dll_source is not None:
        with tempfile.TemporaryDirectory() as tmp:
            dll = extract_dll(dll_source, Path(tmp))
            if not installed.is_file() or installed.read_bytes() != dll.read_bytes():
                plugins.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dll, installed)
                copied = True
    elif not installed.is_file():
        raise InstallError(f"{DLL_NAME} is not in {plugins}. {DOWNLOAD_HINT}")
    config = game_path / CONFIG_PATH
    backup = enable_in_config(config)
    return InstallResult(game_path, installed, copied, old_version,
                         version_of(installed), config, backup)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install and enable the rF2 Shared Memory Map Plugin.")
    parser.add_argument("--game", choices=sorted(TARGETS), default="rf2",
                        help="rf2 (needed) or lmu (optional fallback; LMU has a built-in export)")
    parser.add_argument("--game-path", type=Path, default=None, help="Game install folder")
    parser.add_argument("--dll", type=Path, default=None,
                        help=f"{DLL_NAME} or the author's zip (omit if already in the Plugins folder)")
    parser.add_argument("--check", action="store_true", help="Report status only; change nothing")
    args = parser.parse_args(argv)

    target = TARGETS[args.game]
    game_path = args.game_path or find_install(target)
    if game_path is None:
        print(f"{target.folder} not found in your Steam libraries; pass --game-path.", file=sys.stderr)
        return 1
    installed = game_path / target.plugins_dir / DLL_NAME
    config = game_path / CONFIG_PATH

    if args.check:
        print(f"{target.folder}: {game_path}")
        print(f"  DLL: {installed if installed.is_file() else 'not installed'}"
              + (f" (v{file_version(installed)})" if installed.is_file() else ""))
        state = plugin_enabled(config)
        print(f"  {CONFIG_PATH}: " + {True: "plugin enabled", False: "plugin present but disabled",
                                      None: "no entry for the plugin"}[state])
        return 0 if installed.is_file() and state else 2

    try:
        result = install(target, game_path, args.dll)
    except InstallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if result.copied:
        change = f"v{result.old_version} -> v{result.new_version}" if result.old_version else f"v{result.new_version}"
        print(f"Installed {DLL_NAME} ({change}) to {result.dll_path.parent}")
    else:
        print(f"{DLL_NAME} already in place (v{result.new_version})")
    if result.backup:
        print(f"Enabled it in {result.config} (backup: {result.backup.name})")
    else:
        print(f"Enabled in {result.config}")
    print(f"Start {target.folder}, get on track, then check with: "
          f"racing-layout-check probe --game {target.game_id} --seconds 10")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
