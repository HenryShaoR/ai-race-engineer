"""Phase 5 step 0: verify shared-memory layouts for LMU, rFactor 2 and AMS2.

Three subcommands, all read-only:

- ``find``: locate the game installs (Steam libraries) and the SDK headers they ship.
- ``headers``: parse those headers with libclang (``pip install libclang``) and write the
  struct sizes, field offsets, enum values and numeric constants as JSON. Only layout facts
  are written, never header text, so the output can be used without redistributing headers.
- ``probe``: open the live mappings while the game runs, sample them for a while, and report
  mapping sizes, which offsets behave like update counters or clocks, rF2-style begin/end
  version mismatches, AMS2 sequence-number parity, and a decoded summary when a layout JSON
  is available. A few raw snapshots are saved next to the report.

Output goes under ``data/layouts/`` (gitignored): recordings and snapshots stay local.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import struct
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.game_spec import ShmGameSpec
from racing.sampler.games.rf2.lmu import LMU_PLUGIN_SPEC
from racing.sampler.registry import default_registry

logger = logging.getLogger("racing.devtools.layout_check")

DEFAULT_OUT_DIR = Path("data") / "layouts"

# The plugin's other blocks: no decoder reads them (the telemetry and scoring blocks come from
# the specs), but the probe still looks at them.
RF2_PLUGIN_BLOCKS = [
    "$rFactor2SMMP_Rules$",
    "$rFactor2SMMP_MultiRules$",
    "$rFactor2SMMP_ForceFeedback$",
    "$rFactor2SMMP_Graphics$",
    "$rFactor2SMMP_PitInfo$",
    "$rFactor2SMMP_Weather$",
    "$rFactor2SMMP_Extended$",
]
# rF2 plugin buffers start with mVersionUpdateBegin / mVersionUpdateEnd (uint32 each).
_SCORING_INFO_WATCH = ("mSession", "mGamePhase", "mYellowFlagState", "mSectorFlag", "mNumVehicles",
                       "mInRealtime", "mStartLight")
_VEHICLE_WATCH = ("mFlag", "mUnderYellow", "mInPits", "mPitState", "mCountLapFlag", "mFinishStatus",
                  "mIndividualPhase", "mIsPlayer", "mNumPenalties", "mNumPitstops")

RF2_PLUGIN_ROOTS = {
    "$rFactor2SMMP_Telemetry$": "rF2Telemetry",
    "$rFactor2SMMP_Scoring$": "rF2Scoring",
    "$rFactor2SMMP_Rules$": "rF2Rules",
    "$rFactor2SMMP_MultiRules$": "rF2MultiRules",
    "$rFactor2SMMP_ForceFeedback$": "rF2ForceFeedback",
    "$rFactor2SMMP_Graphics$": "rF2Graphics",
    "$rFactor2SMMP_PitInfo$": "rF2PitInfo",
    "$rFactor2SMMP_Weather$": "rF2Weather",
    "$rFactor2SMMP_Extended$": "rF2Extended",
}
FORCE_FEEDBACK_BLOCK = "$rFactor2SMMP_ForceFeedback$"  # no version header
# The plugin maps rF2MappedBufferVersionBlock {mVersionUpdateBegin, mVersionUpdateEnd} and then
# the buffer struct (MappedBuffer.h), so struct offsets start 8 bytes into the mapping.
RF2_VERSION_BLOCK_SIZE = 8
RF2_VERSIONED_BLOCKS = tuple(b for b in RF2_PLUGIN_ROOTS if b != FORCE_FEEDBACK_BLOCK)
RF2_ROOT_OFFSETS = {b: RF2_VERSION_BLOCK_SIZE for b in RF2_VERSIONED_BLOCKS}


@dataclass(frozen=True)
class GamePreset:
    """What to look for per game. The shared-memory blocks and their setup hints come from the
    game's specs (what the decoder reads); ``extra_mappings`` adds blocks kept for research."""

    game_id: str
    install_dirs: tuple[str, ...]
    header_globs: tuple[str, ...]
    # Mappings no decoder reads, probed after the specs' blocks.
    extra_mappings: tuple[str, ...] = ()
    # Specs besides the registry's whose blocks are probed too (LMU's rF2 plugin source).
    extra_specs: tuple[ShmGameSpec, ...] = ()
    roots: dict[str, str] = field(default_factory=dict)
    # Bytes in front of the root struct in the mapping (rF2 plugin: 8-byte version block).
    root_offsets: dict[str, int] = field(default_factory=dict)
    # Other named kernel objects worth checking for (they are not data mappings).
    lock_mappings: tuple[str, ...] = ()
    lock_events: tuple[str, ...] = ()
    version_header_mappings: tuple[str, ...] = ()
    # Field paths logged on every change (``[*]`` expands over the array); per mapping.
    watch: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Field logged alongside each change for context (session clock).
    watch_clock: dict[str, str] = field(default_factory=dict)

    @property
    def spec_blocks(self) -> tuple[ShmBlockSpec, ...]:
        """The blocks the game's decoder reads, from every source it accepts."""
        spec = default_registry().get(self.game_id)
        if not isinstance(spec, ShmGameSpec):
            raise TypeError(f"{self.game_id} is not a shared-memory game")
        return tuple(b for s in (spec, *self.extra_specs) for b in s.block_specs().values())

    @property
    def mappings(self) -> tuple[str, ...]:
        """The specs' blocks first, then the research-only extras, each once."""
        return tuple(dict.fromkeys((*(b.name for b in self.spec_blocks), *self.extra_mappings)))

    @property
    def setup_hint(self) -> str:
        """How to make the blocks appear: the specs' missing-block hints, each once."""
        return "; ".join(dict.fromkeys(b.missing_hint for b in self.spec_blocks if b.missing_hint))


PRESETS: dict[str, GamePreset] = {
    "lmu": GamePreset(
        game_id="lmu",
        install_dirs=("Le Mans Ultimate",),
        header_globs=("Support/SharedMemoryInterface/**/*.h", "Support/SharedMemoryInterface/**/*.hpp"),
        extra_mappings=("LMUSharedMem", *RF2_PLUGIN_BLOCKS),
        extra_specs=(LMU_PLUGIN_SPEC,),
        roots={"LMU_Data": "SharedMemoryLayout", **RF2_PLUGIN_ROOTS},
        root_offsets=dict(RF2_ROOT_OFFSETS),
        lock_mappings=("LMU_SharedMemoryLockData",),
        lock_events=("LMU_SharedMemoryLockEvent",),
        version_header_mappings=RF2_VERSIONED_BLOCKS,
        watch={"LMU_Data": (
            *(f"data.scoring.scoringInfo.{n}" for n in _SCORING_INFO_WATCH),
            "data.telemetry.playerVehicleIdx",
            *(f"data.scoring.vehScoringInfo[*].{n}" for n in _VEHICLE_WATCH),
            "data.telemetry.telemInfo[*].mLapInvalidated",
            "data.telemetry.telemInfo[*].mTrackLimitsSteps",
        )},
        watch_clock={"LMU_Data": "data.scoring.scoringInfo.mCurrentET"},
    ),
    "rf2": GamePreset(
        game_id="rf2",
        install_dirs=("rFactor 2",),
        header_globs=("Support/**/*.h", "Support/**/*.hpp", "Plugins/**/*.h"),
        extra_mappings=tuple(RF2_PLUGIN_BLOCKS),
        roots=dict(RF2_PLUGIN_ROOTS),
        root_offsets=dict(RF2_ROOT_OFFSETS),
        version_header_mappings=RF2_VERSIONED_BLOCKS,
        watch={"$rFactor2SMMP_Scoring$": (
            *(f"mScoringInfo.{n}" for n in _SCORING_INFO_WATCH),
            *(f"mVehicles[*].{n}" for n in _VEHICLE_WATCH),
        )},
        watch_clock={"$rFactor2SMMP_Scoring$": "mScoringInfo.mCurrentET"},
    ),
    "ams2": GamePreset(
        game_id="ams2",
        install_dirs=("Automobilista 2", "Automobilista 2 Demo"),
        header_globs=("Support/SharedMemory/**/*.h", "Support/SharedMemory/**/*.hpp"),
        roots={"$pcars2$": "SharedMemory"},
        watch={"$pcars2$": (
            "mVersion", "mGameState", "mSessionState", "mRaceState", "mViewedParticipantIndex",
            "mNumParticipants", "mHighestFlagColour", "mHighestFlagReason", "mYellowFlagState",
            "mPitMode", "mPitSchedule", "mLapInvalidated", "mLapsInEvent", "mEnforcedPitStopLap",
            "mParticipantInfo[*].mLapsCompleted", "mParticipantInfo[*].mCurrentSector",
            "mRaceStates[*]", "mPitModes[*]", "mPitSchedules[*]", "mHighestFlagColours[*]",
            "mLapsInvalidated[*]",
        )},
        watch_clock={"$pcars2$": "mEventTimeRemaining"},
    ),
}


# ====================================================================== install discovery


def steam_libraries() -> list[Path]:
    """Steam library roots from the registry plus libraryfolders.vdf (Windows only)."""
    roots: list[Path] = []
    steam_path: str | None = None
    if sys.platform == "win32":
        import winreg

        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for value in ("SteamPath", "InstallPath"):
                        try:
                            steam_path = str(winreg.QueryValueEx(k, value)[0])
                            break
                        except OSError:
                            continue
            except OSError:
                continue
            if steam_path:
                break
    candidates = [Path(steam_path)] if steam_path else []
    candidates.append(Path(r"C:\Program Files (x86)\Steam"))
    for base in candidates:
        vdf = base / "steamapps" / "libraryfolders.vdf"
        if base.exists() and base not in roots:
            roots.append(base)
        if vdf.exists():
            text = vdf.read_text(encoding="utf-8", errors="replace")
            for raw in re.findall(r'"path"\s+"([^"]+)"', text):
                lib = Path(raw.replace("\\\\", "\\"))
                if lib.exists() and lib not in roots:
                    roots.append(lib)
    return roots


def find_install(preset: GamePreset, libraries: Iterable[Path] | None = None) -> Path | None:
    for lib in libraries if libraries is not None else steam_libraries():
        for name in preset.install_dirs:
            path = lib / "steamapps" / "common" / name
            if path.is_dir():
                return path
    return None


def find_headers(preset: GamePreset, install: Path | None) -> list[Path]:
    if install is None:
        return []
    found: list[Path] = []
    for pattern in preset.header_globs:
        for path in sorted(install.glob(pattern)):
            if path.is_file() and path not in found:
                found.append(path)
    return found


# ====================================================================== header layout (libclang)

_STDINT_STUB = """
#pragma once
typedef __INT8_TYPE__ int8_t; typedef __UINT8_TYPE__ uint8_t;
typedef __INT16_TYPE__ int16_t; typedef __UINT16_TYPE__ uint16_t;
typedef __INT32_TYPE__ int32_t; typedef __UINT32_TYPE__ uint32_t;
typedef __INT64_TYPE__ int64_t; typedef __UINT64_TYPE__ uint64_t;
typedef __INTPTR_TYPE__ intptr_t; typedef __UINTPTR_TYPE__ uintptr_t;
typedef __SIZE_TYPE__ size_t;
#ifdef __cplusplus
namespace std { using ::int8_t; using ::uint8_t; using ::int16_t; using ::uint16_t;
  using ::int32_t; using ::uint32_t; using ::int64_t; using ::uint64_t; using ::size_t; }
#endif
"""

_WINDOWS_STUB = """
#pragma once
#include <stdint.h>
typedef unsigned long DWORD; typedef int BOOL; typedef unsigned char BYTE;
typedef unsigned short WORD; typedef void* HANDLE; typedef long LONG; typedef unsigned long ULONG;
typedef unsigned int UINT; typedef wchar_t WCHAR; typedef char CHAR; typedef float FLOAT;
typedef void* LPVOID; typedef const char* LPCSTR; typedef const wchar_t* LPCWSTR;
typedef long long LONGLONG; typedef unsigned long long ULONGLONG; typedef unsigned long long UINT64;
typedef long long INT64; typedef unsigned int UINT32; typedef int INT32; typedef void* HMODULE;
#define TRUE 1
#define FALSE 0
#define WINAPI __stdcall
#define INFINITE 0xFFFFFFFF
#define MAX_PATH 260
"""

_ATOMIC_STUB = """
#pragma once
namespace std { template <class T> struct atomic { T value; }; }
"""

STUB_HEADERS = {
    "windows.h": _WINDOWS_STUB,
    "stdint.h": _STDINT_STUB,
    "cstdint": _STDINT_STUB,
    "cstddef": "#pragma once\ntypedef __SIZE_TYPE__ size_t;\n",
    "stddef.h": "#pragma once\ntypedef __SIZE_TYPE__ size_t;\n",
    "atomic": _ATOMIC_STUB,
}

_MISSING_INCLUDE = re.compile(r"'([^']+)' file not found")
_NUMERIC = re.compile(r"^\(?\s*-?(0[xX][0-9a-fA-F]+|\d+(\.\d*)?([eE][-+]?\d+)?)[uUlLfF]*\s*\)?$")

_INT_KINDS = {"SHORT", "INT", "LONG", "LONGLONG", "INT128", "SCHAR", "CHAR_S"}
_UINT_KINDS = {"USHORT", "UINT", "ULONG", "ULONGLONG", "UINT128", "UCHAR", "CHAR_U"}
# Plain char arrays are strings; signed/unsigned char (int8_t, uint8_t, rF2 flags) are numbers.
_CHAR_KINDS = {"CHAR_S", "CHAR_U"}
_WCHAR_KINDS = {"WCHAR", "CHAR16"}
_FLOAT_KINDS = {"FLOAT", "DOUBLE", "LONGDOUBLE"}


def _strip_tag(spelling: str) -> str:
    for prefix in ("struct ", "class ", "union ", "enum ", "const ", "volatile "):
        while spelling.startswith(prefix):
            spelling = spelling[len(prefix):]
    # Anonymous records are named "(anonymous struct at C:\...\File.hpp:51:9)": keep the file name.
    return re.sub(r" at [^\n]*[\\/]([^\\/]+?:\d+:\d+\))", r" at \1", spelling)


def _under(path: str | None, dirs: list[Path]) -> bool:
    if not path:
        return False
    p = Path(path).resolve()
    return any(p == d or d in p.parents for d in dirs)


def _classify(ci: Any, t: Any) -> tuple[str, str | None]:
    """Return (kind, record name) for a canonical element type."""
    kind = t.kind.name
    if t.kind == ci.TypeKind.RECORD:
        return "record", _strip_tag(t.spelling)
    if t.kind == ci.TypeKind.ENUM:
        return "enum", _strip_tag(t.spelling)
    if kind == "BOOL":
        return "bool", None
    if kind in _CHAR_KINDS:
        return "char", None
    if kind in _WCHAR_KINDS:
        return "wchar", None
    if kind in _INT_KINDS:
        return "int", None
    if kind in _UINT_KINDS or kind == "CHAR32":
        return "uint", None
    if kind in _FLOAT_KINDS:
        return "float", None
    if t.kind == ci.TypeKind.POINTER:
        return "pointer", None
    return "other", None


def _field_entry(ci: Any, f: Any) -> dict[str, Any]:
    t = f.type.get_canonical()
    dims: list[int] = []
    while t.kind in (ci.TypeKind.CONSTANTARRAY,):
        dims.append(int(t.element_count))
        t = t.element_type.get_canonical()
    kind, record = _classify(ci, t)
    if kind == "enum":
        decl = t.get_declaration()  # element type, so enum arrays work too
        underlying = decl.enum_type.get_canonical() if decl.kind == ci.CursorKind.ENUM_DECL else None
        kind = "uint" if underlying is not None and underlying.kind.name in _UINT_KINDS else "int"
    entry: dict[str, Any] = {
        "name": _strip_tag(f.spelling),
        "offset": f.get_field_offsetof() // 8,
        "type": _strip_tag(f.type.spelling),
        "kind": kind,
        "elem_size": t.get_size(),
        "size": f.type.get_size(),
    }
    if dims:
        entry["dims"] = dims
    if record:
        entry["record"] = record
    if f.is_bitfield():
        entry["bit_offset"] = f.get_field_offsetof()
        entry["bit_width"] = f.get_bitfield_width()
    return entry


def _write_stub(stub_dir: Path, include: str) -> None:
    target = stub_dir / include
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STUB_HEADERS.get(Path(include).name.lower(), "#pragma once\n"), encoding="utf-8")


def _parse_header(ci: Any, index: Any, header: Path, include_dirs: list[Path], stub_dir: Path,
                  extra_args: list[str]) -> tuple[Any, list[str]]:
    args = [
        "-x", "c++", "-std=c++17", "--target=x86_64-pc-windows-msvc",
        "-fms-extensions", "-fms-compatibility", "-Wno-everything",
        f"-I{stub_dir}", *(f"-I{d}" for d in include_dirs), *extra_args,
    ]
    options = (
        ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
        | ci.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES
        | ci.TranslationUnit.PARSE_INCOMPLETE
    )
    stubbed: list[str] = []
    for _ in range(40):
        tu = index.parse(str(header), args=args, options=options)
        missing = []
        for diag in tu.diagnostics:
            m = _MISSING_INCLUDE.search(diag.spelling)
            if m and m.group(1) not in stubbed:
                missing.append(m.group(1))
        if not missing:
            return tu, stubbed
        for include in missing:
            _write_stub(stub_dir, include)
            stubbed.append(include)
    return tu, stubbed


def extract_layout(headers: list[Path], *, extra_args: Iterable[str] = (),
                   system_headers: bool = True) -> dict[str, Any]:
    """Struct sizes, field offsets, enums and numeric constants from the given headers.

    With ``system_headers=False`` the MSVC/Windows SDK headers are ignored and missing includes
    are replaced by small stubs (much faster; data structs only use plain types anyway).
    """
    try:
        import clang.cindex as ci
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        raise SystemExit("libclang is not installed: pip install libclang (or pip install -e .[layout])") from exc

    headers = [h.resolve() for h in headers]
    allowed = sorted({h.parent for h in headers})
    index = ci.Index.create()
    records: dict[str, Any] = {}
    enums: dict[str, dict[str, int]] = {}
    constants: dict[str, str] = {}
    diagnostics: list[str] = []
    stubs: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="layout_stubs_") as tmp:
        stub_dir = Path(tmp)
        # One translation unit including every header after <stdint.h>, the way game code
        # consumes them (LMU's InternalsPlugin.hpp uses uint8_t without including <cstdint>).
        wrapper = stub_dir / "layout_wrapper.cpp"
        wrapper.write_text(
            "#include <stdint.h>\n#include <stddef.h>\n"
            + "".join(f'#include "{h.as_posix()}"\n' for h in headers),
            encoding="utf-8",
        )
        args = list(extra_args) + ([] if system_headers else ["-nostdinc", "-nostdinc++"])
        for tu in [None]:
            tu, stubbed = _parse_header(ci, index, wrapper, allowed, stub_dir, args)
            stubs.update(stubbed)
            for diag in tu.diagnostics:
                if diag.severity >= ci.Diagnostic.Error:
                    loc = diag.location
                    where = f"{Path(loc.file.name).name}:{loc.line}" if loc.file else "?"
                    diagnostics.append(f"{where}: {diag.spelling}")
            for c in tu.cursor.walk_preorder():
                loc_file = c.location.file.name if c.location.file else None
                if not _under(loc_file, allowed):
                    continue
                if c.kind in (ci.CursorKind.STRUCT_DECL, ci.CursorKind.CLASS_DECL, ci.CursorKind.UNION_DECL):
                    if not c.is_definition():
                        continue
                    t = c.type.get_canonical()
                    name = _strip_tag(t.spelling)
                    if name in records:
                        continue
                    size = t.get_size()
                    if size < 0:
                        records[name] = {"size": None, "invalid": True, "file": Path(loc_file).name}
                        continue
                    bases = [
                        _strip_tag(b.type.get_canonical().spelling)
                        for b in c.get_children()
                        if b.kind == ci.CursorKind.CXX_BASE_SPECIFIER
                    ]
                    fields = [_field_entry(ci, f) for f in t.get_fields()]
                    if bases:
                        # Single inheritance places the base at offset 0 (all we expect here).
                        for i, base in enumerate(bases):
                            fields.insert(i, {"name": f"<base {base}>", "offset": 0 if i == 0 else None,
                                              "kind": "record", "record": base, "type": base,
                                              "elem_size": None, "size": None, "base": True})
                    records[name] = {
                        "size": size,
                        "align": t.get_align(),
                        "file": Path(loc_file).name,
                        "union": c.kind == ci.CursorKind.UNION_DECL,
                        "fields": fields,
                    }
                elif c.kind == ci.CursorKind.ENUM_DECL and c.is_definition():
                    name = _strip_tag(c.type.get_canonical().spelling) or f"(anonymous {Path(loc_file).name}:{c.location.line})"
                    enums.setdefault(name, {k.spelling: int(k.enum_value) for k in c.get_children()
                                            if k.kind == ci.CursorKind.ENUM_CONSTANT_DECL})
                elif c.kind == ci.CursorKind.MACRO_DEFINITION:
                    tokens = [t.spelling for t in c.get_tokens()]
                    value = " ".join(tokens[1:])
                    if len(tokens) >= 2 and _NUMERIC.match(value):
                        constants.setdefault(c.spelling, value)
                elif c.kind == ci.CursorKind.VAR_DECL and c.type.is_const_qualified():
                    tokens = [t.spelling for t in c.get_tokens()]
                    if "=" in tokens:
                        value = " ".join(tokens[tokens.index("=") + 1:]).rstrip(";").strip()
                        if _NUMERIC.match(value):
                            constants.setdefault(c.spelling, value)

    # Fill in base sizes now that every record is known.
    for rec in records.values():
        for f in rec.get("fields", []):
            if f.get("base") and f["record"] in records:
                f["size"] = f["elem_size"] = records[f["record"]].get("size")

    return {
        "tool": "racing.devtools.layout_check",
        "headers": [
            {"file": h.name, "sha256": hashlib.sha256(h.read_bytes()).hexdigest()} for h in headers
        ],
        "stubbed_includes": sorted(stubs),
        "diagnostics": diagnostics[:50],
        "records": records,
        "enums": enums,
        "constants": constants,
    }


# ====================================================================== layout model


class Layout:
    """Reads a layout JSON (from ``headers``) to resolve offsets and decode snapshots."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.records: dict[str, Any] = data.get("records", {})

    @classmethod
    def load(cls, path: Path) -> Layout:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def size(self, record: str) -> int | None:
        rec = self.records.get(record)
        return rec.get("size") if rec else None

    def pick_root(self, preferred: str | None, mapped_size: int) -> str | None:
        if preferred and self.size(preferred):
            return preferred
        best = None
        for name, rec in self.records.items():
            size = rec.get("size") or 0
            if mapped_size - 4096 < size <= mapped_size and (best is None or size > self.size(best)):
                best = name
        return best

    def _fields(self, record: str) -> list[dict[str, Any]]:
        rec = self.records.get(record) or {}
        return [f for f in rec.get("fields", []) if f.get("offset") is not None]

    def expand(self, record: str, path: str) -> list[tuple[str, int, dict[str, Any]]]:
        """Concrete (path, offset, field) for a dotted path; ``name[*]`` expands an array."""
        results: list[tuple[str, int, dict[str, Any]]] = [("", 0, {"kind": "record", "record": record})]
        for token in path.split("."):
            m = re.fullmatch(r"(\w+)((?:\[(?:\d+|\*)\])*)", token)
            if not m:
                raise KeyError(f"bad path token {token!r} in {path!r}")
            name = m.group(1)
            indices = re.findall(r"\[(\d+|\*)\]", m.group(2))
            nxt: list[tuple[str, int, dict[str, Any]]] = []
            for prefix, off, f in results:
                rec = f.get("record")
                child = next((c for c in self._fields(rec) if c["name"] == name), None) if rec else None
                if child is None:  # look through base classes
                    for base in (c for c in self._fields(rec or "") if c.get("base")):
                        for p, o, cf in self.expand(base["record"], token):
                            nxt.append((f"{prefix}.{p}".lstrip("."), off + base["offset"] + o, cf))
                    continue
                dims = list(child.get("dims") or [])
                elem = child.get("elem_size") or 0
                combos: list[tuple[str, int]] = [("", 0)]
                for depth, idx in enumerate(indices):
                    stride = elem
                    for d in dims[depth + 1:]:
                        stride *= d
                    choices = range(dims[depth]) if idx == "*" else [int(idx)]
                    combos = [(lbl + f"[{i}]", o + i * stride) for lbl, o in combos for i in choices]
                rest = dict(child, dims=dims[len(indices):])
                for lbl, o in combos:
                    nxt.append((f"{prefix}.{name}{lbl}".lstrip("."), off + child["offset"] + o, rest))
            results = nxt
        if not results:
            raise KeyError(path)
        return results

    def read(self, f: dict[str, Any], data: bytes, offset: int) -> Any:
        """Decode one field (as returned by ``expand``) at an absolute offset."""
        return self._decode_value(f, data, offset, list(f.get("dims") or []), 8, 0)

    def resolve(self, record: str, offset: int, _depth: int = 0) -> str | None:
        """Field path at ``offset`` bytes inside ``record`` (e.g. ``scoring.vehs[3].mLapDist``)."""
        if _depth > 12:
            return None
        for f in self._fields(record):
            start, total = f["offset"], f.get("size") or 0
            if not (start <= offset < start + total):
                continue
            rel = offset - start
            label = f["name"]
            elem = f.get("elem_size") or total
            dims = f.get("dims") or []
            if dims and elem:
                flat = rel // elem
                rel -= flat * elem
                index_parts = []  # row-major indices from the flat element number
                for d in reversed(dims):
                    index_parts.insert(0, flat % d)
                    flat //= d
                label += "".join(f"[{i}]" for i in index_parts)
            if f.get("kind") == "record" and f.get("record"):
                inner = self.resolve(f["record"], rel, _depth + 1)
                if f.get("base"):
                    return inner or label
                return f"{label}.{inner}" if inner else label
            return label if rel == 0 else f"{label}+{rel}"
        return None

    def decode(self, record: str, data: bytes, base: int = 0, *, max_elems: int = 2,
               _depth: int = 0) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if _depth > 12:
            return out
        for f in self._fields(record):
            off = base + f["offset"]
            dims = f.get("dims") or []
            try:
                value = self._decode_value(f, data, off, dims, max_elems, _depth)
            except (struct.error, IndexError):
                value = "<out of range>"
            if f.get("base") and isinstance(value, dict):
                out.update(value)
            else:
                out[f["name"]] = value
        return out

    def _decode_value(self, f: dict[str, Any], data: bytes, off: int, dims: list[int],
                      max_elems: int, depth: int) -> Any:
        kind = f.get("kind")
        elem = f.get("elem_size") or 0
        if not dims:
            return self._scalar(f, data, off, max_elems, depth)
        if kind in ("char", "wchar") and len(dims) == 1:
            raw = data[off: off + dims[0] * elem]
            if kind == "char":
                return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            return raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
        count, inner = dims[0], dims[1:]
        stride = elem
        for d in inner:
            stride *= d
        values = []
        for i in range(min(count, max_elems)):
            values.append(self._decode_value(f, data, off + i * stride, inner, max_elems, depth))
        if count > max_elems:
            values.append(f"... {count} total")
        return values

    def _scalar(self, f: dict[str, Any], data: bytes, off: int, max_elems: int, depth: int) -> Any:
        kind, size = f.get("kind"), f.get("elem_size") or 0
        if kind == "record":
            return self.decode(f["record"], data, off, max_elems=max_elems, _depth=depth + 1)
        if "bit_width" in f:
            word = int.from_bytes(data[off: off + max(size, 1)], "little")
            return (word >> (f["bit_offset"] % 8)) & ((1 << f["bit_width"]) - 1)
        fmt = {
            ("int", 1): "<b", ("int", 2): "<h", ("int", 4): "<i", ("int", 8): "<q",
            ("char", 1): "<b", ("uint", 1): "<B", ("uint", 2): "<H", ("uint", 4): "<I",
            ("uint", 8): "<Q", ("wchar", 2): "<H", ("float", 4): "<f", ("float", 8): "<d",
            ("bool", 1): "<?",
        }.get((kind, size))
        if fmt is None:
            return f"<{kind} {size}B>"
        value = struct.unpack_from(fmt, data, off)[0]
        if isinstance(value, float):
            return round(value, 4) if value == value and abs(value) != float("inf") else str(value)
        return value


# ====================================================================== live probe


class BlockStats:
    """Streaming per-offset statistics over successive snapshots of one mapping."""

    def __init__(self, size: int) -> None:
        import numpy as np

        self.np = np
        self.size = size
        self.words = size // 4
        self.samples = 0
        self.prev_u32: Any = None
        self.prev_f64: list[Any] = [None, None]
        self.first_u32: Any = None
        self.changed = np.zeros(self.words, dtype=np.uint32)
        self.inc = np.zeros(self.words, dtype=np.uint32)
        self.dec = np.zeros(self.words, dtype=np.uint32)
        self.odd = np.zeros(self.words, dtype=np.uint32)
        nf = [(size - phase) // 8 for phase in (0, 4)]
        self.f_inc = [np.zeros(n, dtype=np.uint32) for n in nf]
        self.f_dec = [np.zeros(n, dtype=np.uint32) for n in nf]
        self.f_first: list[Any] = [None, None]
        self.f_last: list[Any] = [None, None]

    def add(self, data: bytes) -> None:
        np = self.np
        u32 = np.frombuffer(data, dtype="<u4", count=self.words)
        self.odd += (u32 & 1).astype(np.uint32)
        if self.prev_u32 is not None:
            diff = u32.astype(np.int64) - self.prev_u32.astype(np.int64)
            self.changed += diff != 0
            self.inc += diff > 0
            self.dec += diff < 0
        else:
            self.first_u32 = u32.copy()
        self.prev_u32 = u32.copy()
        for phase in (0, 1):
            start = phase * 4
            n = len(self.f_inc[phase])
            f64 = np.frombuffer(data, dtype="<f8", count=n, offset=start)
            prev = self.prev_f64[phase]
            if prev is not None:
                with np.errstate(invalid="ignore"):
                    self.f_inc[phase] += np.isfinite(f64) & (f64 > prev)
                    self.f_dec[phase] += np.isfinite(f64) & (f64 < prev)
            else:
                self.f_first[phase] = f64.copy()
            self.prev_f64[phase] = f64.copy()
            self.f_last[phase] = f64
        self.samples += 1

    def counter_candidates(self, limit: int = 25) -> list[dict[str, Any]]:
        """Offsets that only ever increase (int32 view), most frequently changing first."""
        np = self.np
        if self.samples < 3:
            return []
        steps = self.samples - 1
        # Low bar: rF2-family scoring updates at ~5 Hz, i.e. in ~1 of 12 reads at 60 Hz.
        # Allow a few resets (session restarts) but not values that wander up and down.
        mask = (self.changed >= max(3, steps // 200)) & (self.dec <= np.maximum(2, self.changed // 20))
        out = []
        for word in np.flatnonzero(mask):
            first, last = int(self.first_u32[word]), int(self.prev_u32[word])
            avg_step = abs(last - first) / max(1, int(self.inc[word]))
            if avg_step > 1000:  # pointers, hashes, bit fields, not counters
                continue
            out.append({
                "offset": int(word * 4),
                "changed_in": f"{int(self.changed[word])}/{steps}",
                "first": first,
                "last": last,
                "avg_step": round(avg_step, 3),
                "odd_fraction": round(int(self.odd[word]) / self.samples, 3),
            })
        out.sort(key=lambda c: (-int(c["changed_in"].split("/")[0]), c["offset"]))
        return out[:limit]

    def clock_candidates(self, limit: int = 25) -> list[dict[str, Any]]:
        """Offsets whose float64 view rises steadily (elapsed time, session clock)."""
        np = self.np
        if self.samples < 3:
            return []
        steps = self.samples - 1
        out = []
        for phase in (0, 1):
            first, last = self.f_first[phase], self.f_last[phase]
            with np.errstate(invalid="ignore"):
                ok = (
                    (self.f_inc[phase] >= max(3, steps // 200))
                    & (self.f_dec[phase] <= np.maximum(2, self.f_inc[phase] // 20))
                    & np.isfinite(first) & np.isfinite(last)
                    & (np.abs(last) < 1e7) & (np.abs(first) < 1e7) & (last != first)
                )
            for i in np.flatnonzero(ok):
                out.append({
                    "offset": int(i * 8 + phase * 4),
                    "rose_in": f"{int(self.f_inc[phase][i])}/{steps}",
                    "first": round(float(first[i]), 4),
                    "last": round(float(last[i]), 4),
                })
        out.sort(key=lambda c: (-int(c["rose_in"].split("/")[0]), c["offset"]))
        return out[:limit]

    def summary(self) -> dict[str, Any]:
        steps = max(1, self.samples - 1)
        return {
            "samples": self.samples,
            "bytes_sampled": self.size,
            "words_ever_changed": int((self.changed > 0).sum()),
            "words_changed_every_sample": int((self.changed >= steps).sum()) if self.samples > 1 else 0,
        }


def _open_kernel_object(kind: str, name: str) -> bool:
    """True if a named mapping or event exists (opened read-only/SYNCHRONIZE and closed at once)."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if kind == "event":
        fn = k32.OpenEventW
        access = 0x00100000  # SYNCHRONIZE
    else:
        fn = k32.OpenFileMappingW
        access = 0x0004  # FILE_MAP_READ
    fn.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    fn.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = fn(access, False, name)
    if not handle:
        return False
    k32.CloseHandle(handle)
    return True


def _name_variants(name: str) -> list[str]:
    if name.startswith(("Local\\", "Global\\")):
        return [name]
    return [name, f"Local\\{name}", f"Global\\{name}"]


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "block"


def probe(
    preset: GamePreset,
    *,
    seconds: float,
    hz: float,
    layout: Layout | None,
    out_dir: Path,
    snapshots: int,
    roots: dict[str, str],
    opener: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    if opener is None:
        from racing.sampler.buffers.win32_mapping import SharedBlock

        opener = lambda name: SharedBlock(name)  # noqa: E731

    report: dict[str, Any] = {
        "game": preset.game_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": seconds,
        "hz": hz,
        "setup_hint": preset.setup_hint,
        "layout_loaded": layout is not None,
        "kernel_objects": {},
        "mappings": {},
    }
    for name in preset.lock_mappings:
        report["kernel_objects"][name] = {
            v: _open_kernel_object("mapping", v) for v in _name_variants(name)
        }
    for name in preset.lock_events:
        report["kernel_objects"][name] = {
            v: _open_kernel_object("event", v) for v in _name_variants(name)
        }

    blocks: dict[str, Any] = {}
    for name in preset.mappings:
        entry: dict[str, Any] = {"found": False, "variants_found": []}
        for variant in _name_variants(name):
            try:
                block = opener(variant)
            except FileNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001 - report, don't crash the probe
                entry.setdefault("errors", []).append(f"{variant}: {exc}")
                continue
            entry["variants_found"].append(variant)
            if name not in blocks:
                blocks[name] = block
                entry.update(found=True, opened_as=variant, mapped_size=int(block.size))
            else:
                block.close()
        report["mappings"][name] = entry

    if not blocks:
        report["result"] = f"No mappings found. Is the game running and on track? ({preset.setup_hint})"
        return report

    # LMU's SDK lock: LockData {LONG waiters; LONG busy} in its own mapping. We only read it
    # (never take the lock) to see whether "busy" around our copy flags concurrent writes.
    watches: dict[str, list[tuple[str, int, dict[str, Any]]]] = {}
    clocks: dict[str, tuple[int, dict[str, Any]]] = {}
    if layout:
        for name in blocks:
            base = preset.root_offsets.get(name, 0)
            root = layout.pick_root(roots.get(name), blocks[name].size - base)
            if not root:
                continue
            for path in preset.watch.get(name, ()):
                try:
                    watches.setdefault(name, []).extend(
                        (p, off + base, f) for p, off, f in layout.expand(root, path))
                except KeyError:
                    report["mappings"][name].setdefault("watch_missing", []).append(path)
            clock_path = preset.watch_clock.get(name)
            try:
                found_clock = layout.expand(root, clock_path) if clock_path else []
            except KeyError:
                found_clock = []
            if found_clock:
                clocks[name] = (found_clock[0][1] + base, found_clock[0][2])
    watch_prev: dict[str, dict[str, str]] = {name: {} for name in blocks}
    timeline: list[dict[str, Any]] = []
    max_timeline = 20000

    lock_blocks: dict[str, Any] = {}
    for name in preset.lock_mappings:
        for variant in _name_variants(name):
            try:
                lock_blocks[name] = opener(variant)
                break
            except Exception:  # noqa: BLE001 - absent lock is a finding, not an error
                continue
    lock_stats = {name: {"reads": 0, "busy_before_copy": 0, "busy_after_copy": 0, "waiters_nonzero": 0,
                         "busy_values": {}} for name in lock_blocks}

    def read_lock(name: str) -> tuple[int, int]:
        waiters, busy = struct.unpack_from("<ii", lock_blocks[name].read(8), 0)
        return waiters, busy

    snap_dir = out_dir / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    stats: dict[str, BlockStats] = {}
    sizes: dict[str, int] = {}
    root_for: dict[str, str | None] = {}
    tear: dict[str, dict[str, int]] = {}
    seq_offsets: dict[str, int] = {}
    for name, block in blocks.items():
        entry = report["mappings"][name]
        base = preset.root_offsets.get(name, 0)
        root = layout.pick_root(roots.get(name), block.size - base) if layout else None
        root_for[name] = root
        root_size = layout.size(root) if (layout and root) else None
        size = min(block.size, root_size + base) if root_size else block.size
        sizes[name] = size
        entry.update(root_record=root, root_size=root_size, root_offset=base, sampled_size=size)
        if root_size is not None:
            used = root_size + base
            entry["layout_matches_mapping"] = used <= block.size and block.size - used < 4096
        stats[name] = BlockStats(size)
        tear[name] = {"reads": 0, "begin_end_mismatch": 0, "changed_during_copy": 0, "seq_odd": 0}
        if layout and root:
            for f in layout._fields(root):
                if f["name"] == "mSequenceNumber":
                    seq_offsets[name] = f["offset"] + base

    interval = 1.0 / hz
    deadline = time.monotonic() + seconds
    snap_every = max(seconds / max(1, snapshots), interval)
    next_snap = time.monotonic()
    saved: dict[str, list[str]] = {name: [] for name in blocks}
    first_data: dict[str, bytes] = {}
    last_data: dict[str, bytes] = {}
    started = time.monotonic()
    try:
        while time.monotonic() < deadline:
            tick = time.monotonic()
            take_snap = tick >= next_snap
            for name, block in blocks.items():
                locks_before = {lk: read_lock(lk) for lk in lock_blocks}
                data = block.read(sizes[name])
                head_after = block.read(16)
                for lk, (waiters, busy) in locks_before.items():
                    ls = lock_stats[lk]
                    _, busy_after = read_lock(lk)
                    ls["reads"] += 1
                    ls["busy_before_copy"] += int(busy != 0)
                    ls["busy_after_copy"] += int(busy_after != 0)
                    ls["waiters_nonzero"] += int(waiters != 0)
                    key = str(busy)
                    ls["busy_values"][key] = ls["busy_values"].get(key, 0) + 1
                t = tear[name]
                t["reads"] += 1
                if name in preset.version_header_mappings and len(data) >= 8:
                    begin, end = struct.unpack_from("<II", data, 0)
                    if begin != end:
                        t["begin_end_mismatch"] += 1
                    if head_after[:4] != data[:4]:
                        t["changed_during_copy"] += 1
                if name in seq_offsets:
                    off = seq_offsets[name]
                    seq = struct.unpack_from("<I", data, off)[0]
                    after = struct.unpack_from("<I", block.read(off + 4), off)[0]
                    t["seq_odd"] += seq & 1
                    t["changed_during_copy"] += int(after != seq)
                stats[name].add(data)
                if name in watches and len(timeline) < max_timeline:
                    prev = watch_prev[name]
                    clock = None
                    for path, off, f in watches[name]:
                        try:
                            value = layout.read(f, data, off)
                        except (struct.error, IndexError):
                            continue
                        key = json.dumps(value, default=str)
                        old = prev.get(path)
                        if old == key:
                            continue
                        prev[path] = key
                        if old is None:  # first sample is the baseline, not a change
                            continue
                        if clock is None and name in clocks:
                            clock = layout.read(clocks[name][1], data, clocks[name][0])
                        timeline.append({"t": round(time.monotonic() - started, 2), "et": clock,
                                         "path": path, "old": json.loads(old), "new": value})
                first_data.setdefault(name, data)
                last_data[name] = data
                if take_snap and len(saved[name]) < snapshots:
                    path = snap_dir / f"{_safe_filename(name)}_{len(saved[name]):02d}.bin"
                    path.write_bytes(data)
                    saved[name].append(path.name)
            if take_snap:
                next_snap = tick + snap_every
            sleep_for = interval - (time.monotonic() - tick)
            if sleep_for > 0:
                time.sleep(sleep_for)
    except KeyboardInterrupt:  # Ctrl-C ends sampling early but still writes the report
        report["interrupted"] = True
    finally:
        report["sampled_seconds"] = round(time.monotonic() - started, 1)
        for block in [*blocks.values(), *lock_blocks.values()]:
            block.close()

    report["lock_sampling"] = lock_stats
    report["timeline"] = timeline
    report["timeline_truncated"] = len(timeline) >= max_timeline
    if layout:  # non-default baseline values of watched fields, for reading the timeline
        report["watch_baseline"] = {
            name: {p: json.loads(v) for p, v in prev.items() if json.loads(v) not in (0, False, "", None)}
            for name, prev in watch_prev.items()
        }
    for name in blocks:
        entry = report["mappings"][name]
        st = stats[name]
        entry["stats"] = st.summary()
        entry["update_hz_estimate"] = None
        counters = st.counter_candidates()
        clocks = st.clock_candidates()
        root = root_for[name]
        if layout and root:
            for c in counters + clocks:
                base = preset.root_offsets.get(name, 0)
                c["field"] = (layout.resolve(root, c["offset"] - base) if c["offset"] >= base
                              else ("mVersionUpdateBegin", "mVersionUpdateEnd")[c["offset"] // 4]
                              if c["offset"] < 8 else f"<prefix+{c['offset']}>")
        if counters:
            top = int(counters[0]["changed_in"].split("/")[0])
            entry["update_hz_estimate"] = round(top / max(report["sampled_seconds"], 1e-6), 1)
        entry["counter_candidates"] = counters
        entry["clock_candidates"] = clocks
        entry["tear_checks"] = tear[name]
        if name in seq_offsets:
            entry["sequence_offset"] = seq_offsets[name]
        entry["snapshots"] = saved[name]
        if layout and root:
            base = preset.root_offsets.get(name, 0)
            entry["decoded_first"] = layout.decode(root, first_data[name], base)
            entry["decoded_last"] = layout.decode(root, last_data[name], base)
    report["result"] = "ok"
    return report


# ====================================================================== CLI


def _cmd_find(args: argparse.Namespace) -> int:
    libraries = steam_libraries()
    print("Steam libraries:", *(str(p) for p in libraries) or ["(none found)"], sep="\n  ")
    for game_id in (args.game or sorted(PRESETS)):
        preset = PRESETS[game_id]
        install = Path(args.install) if args.install else find_install(preset, libraries)
        print(f"\n[{game_id}] install: {install or 'not found (use --install DIR)'}")
        for h in find_headers(preset, install):
            print(f"  header: {h}")
        if game_id == "rf2":
            print("  (rF2 plugin layout: pass the plugin's rF2State.h with --header)")
    return 0


def _cmd_headers(args: argparse.Namespace) -> int:
    preset = PRESETS[args.game]
    headers = [Path(h) for h in args.header or []]
    if not headers:
        install = Path(args.install) if args.install else find_install(preset)
        headers = find_headers(preset, install)
    if not headers:
        print(f"No headers found for {args.game}; pass --install DIR or --header FILE", file=sys.stderr)
        return 2
    print("Parsing:", *(str(h) for h in headers), sep="\n  ")
    layout = extract_layout(headers, extra_args=args.clang_arg or [],
                            system_headers=not args.no_system_headers)
    layout["game"] = args.game
    out = Path(args.out) if args.out else DEFAULT_OUT_DIR / f"{args.game}_headers.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(layout, indent=1), encoding="utf-8")
    valid = sum(1 for r in layout["records"].values() if r.get("size"))
    print(f"\n{valid} records, {len(layout['enums'])} enums, {len(layout['constants'])} constants -> {out}")
    if layout["stubbed_includes"]:
        print("Stubbed includes (not installed):", ", ".join(layout["stubbed_includes"]))
    if layout["diagnostics"]:
        print(f"{len(layout['diagnostics'])} parse errors (first 5):")
        for d in layout["diagnostics"][:5]:
            print("  ", d)
    for name, rec in sorted(layout["records"].items()):
        if rec.get("size") and rec["size"] >= 1024:
            print(f"  {name}: {rec['size']} bytes")
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    preset = PRESETS[args.game]
    layout_path = Path(args.layout) if args.layout else DEFAULT_OUT_DIR / f"{args.game}_headers.json"
    layout = Layout.load(layout_path) if layout_path.exists() else None
    if layout is None:
        print(f"(no layout at {layout_path}; run 'headers' first for field names)")
    roots = dict(preset.roots)
    for item in args.root or []:
        mapping, _, record = item.partition("=")
        roots[mapping] = record
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) if args.out else DEFAULT_OUT_DIR / f"{args.game}_probe_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.label:
        print(f"Label: {args.label}")
    print(f"Sampling {args.game} for {args.seconds:.0f}s at {args.hz:.0f} Hz ...")
    report = probe(preset, seconds=args.seconds, hz=args.hz, layout=layout, out_dir=out_dir,
                   snapshots=args.snapshots, roots=roots)
    report["label"] = args.label
    (out_dir / "report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    for name, entry in report["mappings"].items():
        if not entry.get("found"):
            print(f"  {name}: not found")
            continue
        line = f"  {name}: {entry['mapped_size']} bytes mapped"
        if entry.get("root_record"):
            line += f", layout {entry['root_record']} = {entry['root_size']} bytes"
            line += " (matches)" if entry.get("layout_matches_mapping") else " (MISMATCH)"
        print(line)
        tear = entry.get("tear_checks", {})
        print(f"    reads {tear.get('reads')}, begin/end mismatch {tear.get('begin_end_mismatch')}, "
              f"changed during copy {tear.get('changed_during_copy')}, update ~{entry.get('update_hz_estimate')} Hz")
    for name, found in report["kernel_objects"].items():
        print(f"  {name}: {'exists' if any(found.values()) else 'not found'}")
    print(f"\n{report['result']}\nReport: {out_dir / 'report.json'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_find = sub.add_parser("find", help="Locate game installs and shipped SDK headers")
    p_find.add_argument("--game", action="append", choices=sorted(PRESETS))
    p_find.add_argument("--install", help="Game install directory (skips Steam lookup)")
    p_find.set_defaults(func=_cmd_find)

    p_head = sub.add_parser("headers", help="Extract struct layouts from headers with libclang")
    p_head.add_argument("--game", required=True, choices=sorted(PRESETS))
    p_head.add_argument("--install", help="Game install directory (skips Steam lookup)")
    p_head.add_argument("--header", action="append", help="Header file to parse (repeatable)")
    p_head.add_argument("--clang-arg", action="append", help="Extra clang argument (repeatable)")
    p_head.add_argument("--no-system-headers", action="store_true",
                        help="Stub windows.h etc. instead of parsing the Windows SDK (faster)")
    p_head.add_argument("--out", help=f"Output JSON (default {DEFAULT_OUT_DIR}/<game>_headers.json)")
    p_head.set_defaults(func=_cmd_headers)

    p_probe = sub.add_parser("probe", help="Sample live mappings while the game runs")
    p_probe.add_argument("--game", required=True, choices=sorted(PRESETS))
    p_probe.add_argument("--seconds", type=float, default=20.0)
    p_probe.add_argument("--hz", type=float, default=60.0)
    p_probe.add_argument("--snapshots", type=int, default=8, help="Raw snapshots saved per mapping")
    p_probe.add_argument("--layout", help="Layout JSON (default: output of 'headers' for this game)")
    p_probe.add_argument("--root", action="append", help="MAPPING=RECORD root override (repeatable)")
    p_probe.add_argument("--label", help="Free text saved in the report, e.g. 'race, 10 AI, lap 2'")
    p_probe.add_argument("--out", help="Output directory (default data/layouts/<game>_probe_<time>)")
    p_probe.set_defaults(func=_cmd_probe)
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
