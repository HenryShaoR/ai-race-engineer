"""Steering input per game, as -100 (full left) to 100 (full right).

Left is negative in every game: checked against recordings (AC's oval steers left on average, F1
at Sakhir right) and shared-memory snapshots (AMS2 offset 6872, rF2/LMU offset 436).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from racing.sampler.decoders.field_map import VIEW_KEY
from racing.sampler.games.ac.ac import AC_SPEC
from racing.sampler.games.ams2.ams2 import AMS2_SPEC
from racing.sampler.games.rf2.lmu import LMU_SPEC
from racing.sampler.games.rf2.rf2 import RF2_SPEC


def _steer(spec, view) -> float | None:
    field = spec.build_field_map()["own_car.steer_pct"]
    raw = field.extractor(b"", {VIEW_KEY: view})
    return field.transform(raw) if field.transform is not None and raw is not None else raw


def test_ac_steering() -> None:
    view = SimpleNamespace(physics=SimpleNamespace(steerAngle=-0.25))
    assert _steer(AC_SPEC, view) == -25.0


def test_ams2_steering() -> None:
    assert _steer(AMS2_SPEC, SimpleNamespace(sm=SimpleNamespace(mSteering=0.5))) == 50.0


@pytest.mark.parametrize("spec", [RF2_SPEC, LMU_SPEC], ids=["rf2", "lmu"])
def test_rf2_steering(spec) -> None:
    view = SimpleNamespace(player=object(), player_telemetry=SimpleNamespace(mFilteredSteering=-1.0))
    assert _steer(spec, view) == -100.0
