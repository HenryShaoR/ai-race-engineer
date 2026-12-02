"""Install the AiRaceEngineer Python app into Assetto Corsa.

AC's own shared memory only covers the player's car. The app copies every car into the
``Local\\acpmf_airaceengineer`` block that the sampler reads (leaderboard, gaps, lap validity).

    python -m racing.devtools.install_ac_app [--ac-path "D:\\SteamLibrary\\steamapps\\common\\assettocorsa"]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

APP_NAME = "AiRaceEngineer"
AC_FOLDER = "assettocorsa"
APP_SOURCE = Path(__file__).resolve().parents[3] / "integrations" / "assettocorsa" / "apps" / "python" / APP_NAME

ENABLE_HINT = (
    "Enable it once as a Python app: Content Manager > Settings > Assetto Corsa > Python apps "
    "(or the original launcher: Options > General > UI Modules), tick AiRaceEngineer. In a session "
    "its small window (right-hand app bar) shows how many cars it is writing; check with: "
    "python -m racing.devtools.record probe --game ac"
)


def default_steam_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import winreg

        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for name in ("SteamPath", "InstallPath"):
                        try:
                            roots.append(Path(winreg.QueryValueEx(k, name)[0]))
                        except OSError:
                            pass
            except OSError:
                pass
    except ImportError:
        pass
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            roots.append(Path(base) / "Steam")
    seen: list[Path] = []
    for r in roots:
        if r not in seen:
            seen.append(r)
    return seen


def library_folders(steam_root: Path) -> list[Path]:
    """Steam library folders listed in libraryfolders.vdf, plus the Steam root itself."""
    folders = [steam_root]
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return folders
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        folders.append(Path(match.group(1).replace("\\\\", "\\")))
    return folders


def find_ac(steam_roots: list[Path] | None = None) -> Path | None:
    for root in steam_roots if steam_roots is not None else default_steam_roots():
        for lib in library_folders(root):
            candidate = lib / "steamapps" / "common" / AC_FOLDER
            if (candidate / "apps" / "python").is_dir():
                return candidate
    return None


def install(ac_path: Path, source: Path = APP_SOURCE) -> Path:
    """Copy the app into <AC>/apps/python/AiRaceEngineer, replacing an older copy."""
    if not source.is_dir():
        raise FileNotFoundError(f"App source not found: {source}")
    python_apps = ac_path / "apps" / "python"
    if not python_apps.is_dir():
        raise FileNotFoundError(f"{ac_path} does not look like an Assetto Corsa folder (no apps\\python)")
    target = python_apps / APP_NAME
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the AiRaceEngineer app into Assetto Corsa.")
    parser.add_argument("--ac-path", type=Path, default=None, help="Assetto Corsa install folder")
    args = parser.parse_args(argv)
    ac_path = args.ac_path or find_ac()
    if ac_path is None:
        print("Assetto Corsa not found in your Steam libraries; pass --ac-path.", file=sys.stderr)
        return 1
    try:
        target = install(ac_path)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Installed {APP_NAME} to {target}")
    print(ENABLE_HINT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
