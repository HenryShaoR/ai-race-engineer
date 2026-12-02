"""FieldMapDecoder: a field whose extractor raises stays unset, and the failure is logged once."""

from __future__ import annotations

import logging

import pytest

from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.decoders.field_map import FieldMapDecoder, FieldSpec


def _broken(_payload: bytes, _cache: object) -> float:
    raise ValueError("offset past the end of the block")


def _snapshot(seq: int) -> RawSnapshot:
    return RawSnapshot(timestamp_s=float(seq), slots={"physics": RawSlot("physics", b"\x00", float(seq), seq)})


def test_a_failing_extractor_leaves_the_field_unset_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    decoder = FieldMapDecoder(
        game_id="test",
        field_map={
            "own_car.speed_kph": FieldSpec("physics", _broken),
            "own_car.gear": FieldSpec("physics", lambda _p, _c: 3),
        },
    )
    with caplog.at_level(logging.WARNING, logger="racing.sampler.decoder"):
        frames = [decoder.decode(_snapshot(seq)) for seq in (1, 2, 3)]

    assert all(f.own_car is not None and f.own_car.gear == 3 and f.own_car.speed_kph is None for f in frames)
    warnings = [r for r in caplog.records if "own_car.speed_kph" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info is not None
