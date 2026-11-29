"""AC and ACC car damage: physics.carDamage (both games) and suspensionDamage (ACC)."""

from __future__ import annotations

from racing.common.canonical import Provenance
from racing.sampler.games.ac.ac import AC_SPEC, CAR_DAMAGE_PCT_PER_UNIT
from racing.sampler.games.ac.acc import ACC_SPEC, SUSPENSION_DAMAGE_PCT_PER_UNIT
from tests.support.ac import ac_graphics, ac_physics, ac_static, decode_ac
from tests.support.acc import acc_graphics, acc_physics, acc_static, decode_acc


def _ac(**physics: object):
    dec = decode_ac()
    return dec(1.0, static=ac_static(), physics=ac_physics(packet_id=1, **physics), graphics=ac_graphics(packet_id=1))


def _acc(**physics: object):
    dec = decode_acc()
    return dec(1.0, static=acc_static(), physics=acc_physics(packet_id=1, **physics), graphics=acc_graphics(packet_id=1))


def test_ac_aero_damage_is_the_worst_car_damage_value() -> None:
    own = _ac(carDamage=[4.0, 0.0, 12.5, 9.9, 0.0]).own_car
    assert own.aero_damage_pct == round(12.5 * CAR_DAMAGE_PCT_PER_UNIT, 1)
    assert _ac().own_car.aero_damage_pct == 0.0


def test_ac_damage_is_capped_at_100() -> None:
    assert _ac(carDamage=[0.0, 0.0, 0.0, 0.0, 1e6]).own_car.aero_damage_pct == 100.0


def test_ac_reports_no_suspension_engine_or_detached_damage() -> None:
    caps = AC_SPEC.build_decoder().capabilities()
    assert caps["own_car.aero_damage_pct"] == Provenance.NATIVE
    for name in ("suspension_damage_pct", "engine_damage_pct", "part_detached", "engine_overheating"):
        assert caps[f"own_car.{name}"] == Provenance.UNAVAILABLE


def test_acc_aero_and_suspension_damage() -> None:
    own = _acc(carDamage=[0.0, 30.0, 0.0, 0.0, 0.0], suspensionDamage=[0.0, 0.0, 8.0, 2.0]).own_car
    assert own.aero_damage_pct == round(30.0 * CAR_DAMAGE_PCT_PER_UNIT, 1)
    assert own.suspension_damage_pct == round(8.0 * SUSPENSION_DAMAGE_PCT_PER_UNIT, 1)
    assert ACC_SPEC.build_decoder().capabilities()["own_car.suspension_damage_pct"] == Provenance.NATIVE
