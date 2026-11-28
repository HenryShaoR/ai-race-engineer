"""Cross-check the sparse rF2/LMU structs against layouts extracted from the real headers.

``racing-layout-check headers --game lmu`` / ``--game rf2`` writes data/layouts/*_headers.json
(gitignored, made from the game's or plugin's own headers). When those files exist, every
field declared in rf2_structs.py must match the header's offset and size; otherwise the test
is skipped.
"""

from __future__ import annotations

import ctypes
import json
from pathlib import Path

import pytest

from racing.sampler.decoders.maps.rf2_structs import (
    Rf2ScoringInfo,
    Rf2VehicleScoring,
    Rf2VehicleTelemetry,
    Rf2Wheel,
)
from tests.support.paths import REPO_ROOT

LAYOUTS = REPO_ROOT / "data" / "layouts"
# our struct -> (LMU header record, rF2 plugin record)
RECORDS = {
    Rf2Wheel: ("TelemWheelV01", "rF2Wheel"),
    Rf2VehicleTelemetry: ("TelemInfoV01", "rF2VehicleTelemetry"),
    Rf2ScoringInfo: ("ScoringInfoV01", "rF2ScoringInfo"),
    Rf2VehicleScoring: ("VehicleScoringInfoV01", "rF2VehicleScoring"),
}
RENAMED = {"mWheels": {"lmu": "mWheel"}}  # same field, different name per header


def _declared(struct_type: type[ctypes.Structure]) -> list[tuple[str, int, int]]:
    return [
        (name, getattr(struct_type, name).offset, ctypes.sizeof(ctype))
        for name, ctype in struct_type._fields_
        if not name.startswith("_pad_")
    ]


@pytest.mark.parametrize("game", ["lmu", "rf2"])
def test_struct_offsets_match_headers(game: str) -> None:
    path = LAYOUTS / f"{game}_headers.json"
    if not path.exists():
        pytest.skip(f"{path} not present (run racing-layout-check headers --game {game})")
    records = json.loads(path.read_text(encoding="utf-8"))["records"]
    checked = 0
    for struct_type, (lmu_name, rf2_name) in RECORDS.items():
        record = records[lmu_name if game == "lmu" else rf2_name]
        assert record["size"] == ctypes.sizeof(struct_type), struct_type.__name__
        fields = {f["name"]: f for f in record["fields"]}
        for name, offset, size in _declared(struct_type):
            header_name = RENAMED.get(name, {}).get(game, name)
            field = fields.get(header_name)
            if field is None:
                # LMU-only fields sit in rF2's spare bytes; they must not overlap a named field.
                assert game == "rf2", f"{struct_type.__name__}.{name} missing from the LMU header"
                overlapping = [f["name"] for f in record["fields"]
                               if f["offset"] < offset + size and offset < f["offset"] + (f.get("size") or 0)
                               and not f["name"].startswith("mExpansion")]
                assert not overlapping or name == "mDeltaBest", (name, overlapping)
                continue
            assert (field["offset"], field["size"]) == (offset, size), f"{struct_type.__name__}.{name}"
            checked += 1
    assert checked > 50
