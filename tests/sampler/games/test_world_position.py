"""Each game's world position for the track map: the player's car, axes as the canonical model says.

Plotted with x to the right and z downward, a track must not come out mirrored. That was checked
against real recordings (F1 25/26, AC, ACC) and shared-memory snapshots (rF2, LMU): rF2 and LMU
report x the other way, so their x is negated.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from racing.sampler.decoders.field_map import VIEW_KEY
from racing.sampler.games.ac.ac import AC_SPEC
from racing.sampler.games.ac.acc import ACC_SPEC
from racing.sampler.games.ams2.ams2 import AMS2_SPEC
from racing.sampler.games.rf2.lmu import LMU_SPEC
from racing.sampler.games.rf2.rf2 import RF2_SPEC


def _read(spec, view) -> tuple[float | None, float | None]:
    fields = spec.build_field_map()
    return tuple(fields[f"own_car.world_{axis}"].extractor(b"", {VIEW_KEY: view}) for axis in "xz")


def test_ac_reads_the_players_coordinates() -> None:
    view = SimpleNamespace(graphics=SimpleNamespace(carCoordinates=(12.34, 5.0, -56.78)))
    assert _read(AC_SPEC, view) == (12.3, -56.8)
    assert _read(AC_SPEC, SimpleNamespace(graphics=None)) == (None, None)


def test_acc_finds_the_player_among_all_cars() -> None:
    coords = [(1.0, 0.0, 2.0), (30.0, 0.0, -40.0), (5.0, 0.0, 6.0)]
    view = SimpleNamespace(graphics=SimpleNamespace(activeCars=3, carCoordinates=coords, carID=[7, 9, 11], playerCarID=9))
    assert _read(ACC_SPEC, view) == (30.0, -40.0)
    view.graphics.playerCarID = 99  # not in the list yet
    assert _read(ACC_SPEC, view) == (None, None)


@pytest.mark.parametrize("spec", [RF2_SPEC, LMU_SPEC], ids=["rf2", "lmu"])
def test_rf2_and_lmu_negate_x(spec) -> None:
    view = SimpleNamespace(player=object(), player_telemetry=SimpleNamespace(mPos=(100.0, 19.0, -300.0)))
    assert _read(spec, view) == (-100.0, -300.0)


def test_ams2_reads_the_viewed_participant() -> None:
    view = SimpleNamespace(player=SimpleNamespace(mWorldPosition=(-107.04, -23.0, 175.6)))
    assert _read(AMS2_SPEC, view) == (-107.0, 175.6)


@pytest.mark.parametrize("packets", ["F1_25_PACKETS", "F1_26_PACKETS"])
def test_f1_motion_packets_give_the_players_position(packets: str) -> None:
    from tests.support import f1_packets

    builder = getattr(f1_packets, packets)
    payload = builder.pack_motion_packet(cars={3: (-250.5, 812.25)}, player_car_index=3)
    assert len(payload) == {"F1_25_PACKETS": 1349, "F1_26_PACKETS": 1325}[packets]  # as the games send them
    car = builder.spec.player_car(builder.spec.parse_motion_packet(payload))
    assert (car.world_x, car.world_z) == (-250.5, 812.25)


@pytest.mark.parametrize("packets", ["F1_25_PACKETS", "F1_26_PACKETS"])
def test_f1_decodes_an_old_recordings_motion_packet(packets: str) -> None:
    """Recordings made before the motion packet was decoded carry it as "f1.packet_0"."""
    from racing.sampler.buffers.base import RawSlot, RawSnapshot
    from tests.support import f1_packets

    builder = getattr(f1_packets, packets)
    payload = builder.pack_motion_packet(cars={3: (-250.5, 812.25)}, player_car_index=3)
    frame = builder.spec.build_decoder().decode(
        RawSnapshot(timestamp_s=1.0, slots={"f1.packet_0": RawSlot("f1.packet_0", payload, 1.0, 1)})
    )
    assert frame.own_car is not None and (frame.own_car.world_x, frame.own_car.world_z) == (-250.5, 812.2)
