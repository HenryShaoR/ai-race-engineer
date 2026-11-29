"""Golden replay snapshots per game: what the sampler writes and what every tool answers.

Each scenario writes a synthetic recording, replays it through the Sampler and compares the
normalised dump with ``snapshots/<name>.json``. A refactor must leave every snapshot
unchanged. A deliberate behaviour change regenerates them and the diff is reviewed:

    UPDATE_GOLDEN=1 python -m pytest tests/golden
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

import pytest

from racing.devtools.golden import diff, dump_replay, to_text
from tests.support.ac import _write_ac_race, _write_ac_session
from tests.support.ac_app import _write_app_race
from tests.support.acc import _write_acc_race
from tests.support.acc_broadcast import _write_composite_race
from tests.support.ams2 import _write_race as _write_ams2_race
from tests.support.f1 import _build_f1_replay_fixture
from tests.support.rf2 import _write_lmu_timed_race, _write_rf2_race

SNAPSHOTS = Path(__file__).parent / "snapshots"

SCENARIOS: dict[str, Callable[[Path], object]] = {
    "f1_25_race": _build_f1_replay_fixture,
    "ac_practice": _write_ac_session,
    "ac_race": _write_ac_race,
    "ac_app_race": _write_app_race,
    "acc_race": _write_acc_race,
    "acc_broadcast_race": _write_composite_race,
    "rf2_race": _write_rf2_race,
    "lmu_timed_race": _write_lmu_timed_race,
    "ams2_race": _write_ams2_race,
    "ams2_timed_race": lambda path: _write_ams2_race(path, timed=True),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_golden_replay(name: str, tmp_path: Path) -> None:
    rec = tmp_path / f"{name}.rec"
    SCENARIOS[name](rec)
    actual = to_text(dump_replay(rec))
    snapshot = SNAPSHOTS / f"{name}.json"
    if os.environ.get("UPDATE_GOLDEN") or not snapshot.exists():
        SNAPSHOTS.mkdir(exist_ok=True)
        snapshot.write_text(actual, encoding="utf-8")
        if not os.environ.get("UPDATE_GOLDEN"):
            pytest.fail(f"{snapshot.name} was missing and has been written; review and commit it")
        return
    expected = snapshot.read_text(encoding="utf-8")
    assert expected == actual, "\n" + diff(expected, actual, name=snapshot.name)
