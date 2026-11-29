"""AC and ACC car damage: physics.carDamage (both games) and suspensionDamage (ACC)."""

from __future__ import annotations

from racing.common.canonical import Provenance
from racing.sampler.games.ac.ac import AC_SPEC
from racing.sampler.games.ac.acc import ACC_SPEC
from tests.support.ac import ac_graphics, ac_physics, ac_static, decode_ac
from tests.support.acc import acc_graphics, acc_physics, acc_static, decode_acc


def _ac(**physics: object):
    dec = decode_ac()
    return dec(1.0, static=ac_static(), physics=ac_physics(packet_id=1, **physics), graphics=ac_graphics(packet_id=1))


def _acc(**physics: object):
    dec = decode_acc()
    return dec(1.0, static=acc_static(), physics=acc_physics(packet_id=1, **physics), graphics=acc_graphics(packet_id=1))


def test_ac_aero_damage_is_the_worst_car_damage_value() -> None:
    # data/ac_crash.rec: front and right body after a wreck (the centre is the worst zone).
    own = _ac(carDamage=[174.516, 0.0, 0.0, 186.931, 186.931]).own_car
    assert own.aero_damage_pct == 100.0
    assert _ac(carDamage=[4.0, 0.0, 12.5, 9.9, 12.5]).own_car.aero_damage_pct == 6.9  # 12.5 of 180
    assert _ac().own_car.aero_damage_pct == 0.0


def test_ac_damage_is_capped_at_100() -> None:
    assert _ac(carDamage=[0.0, 0.0, 0.0, 0.0, 1e6]).own_car.aero_damage_pct == 100.0


def test_ac_reports_no_suspension_engine_or_detached_damage() -> None:
    caps = AC_SPEC.build_decoder().capabilities()
    assert caps["own_car.aero_damage_pct"] == Provenance.NATIVE
    for name in ("suspension_damage_pct", "engine_damage_pct", "part_detached", "engine_overheating"):
        assert caps[f"own_car.{name}"] == Provenance.UNAVAILABLE


def test_acc_aero_damage_is_the_worst_zone_on_the_calibrated_scale() -> None:
    # Values from data/acc_crash.rec after the second hit; carDamage[4] is the zones' sum.
    own = _acc(carDamage=[200.418, 159.578, 18.811, 63.21, 442.017]).own_car
    assert own.aero_damage_pct == 33.4  # the front, 200 of the 600 that left a car without power
    assert _acc(carDamage=[632.755, 0.0, 0.0, 0.0, 632.755]).own_car.aero_damage_pct == 100.0


def test_acc_suspension_damage_is_a_fraction_per_corner() -> None:
    own = _acc(suspensionDamage=[0.0, 0.1414, 0.0, 0.0]).own_car  # right front, first hit
    assert own.suspension_damage_pct == 14.1
    assert _acc(suspensionDamage=[0.5569, 0.735, 0.3936, 0.5712]).own_car.suspension_damage_pct == 73.5
    assert ACC_SPEC.build_decoder().capabilities()["own_car.suspension_damage_pct"] == Provenance.NATIVE


# ACC engine failure: patterns from crash recordings, at 10 Hz.


def _engine(driver, ts: float, *, running: bool, speed: float, gas: float = 0.0, starter: bool = False):
    physics = acc_physics(packet_id=int(ts * 10) + 1, isEngineRunning=running, speedKmh=speed, gas=gas,
                          starterEngineOn=starter)
    return driver(ts, static=acc_static(), physics=physics, graphics=acc_graphics(packet_id=1)).own_car.engine_failed


def _run(driver, start: float, end: float, **state) -> list[bool]:
    return [_engine(driver, start + i / 10, **state) for i in range(int(round((end - start) * 10)))]


def test_acc_engine_fails_when_it_stops_while_moving_and_will_not_restart() -> None:
    drive = decode_acc()
    assert not any(_run(drive, 0.0, 2.0, running=True, speed=200.0))
    assert not any(_run(drive, 2.0, 3.0, running=False, speed=12.0))  # wrecked, rolling to a stop
    cranking = _run(drive, 3.0, 7.0, running=False, speed=0.0, gas=1.0, starter=True)
    assert cranking.index(True) == 30  # after 3 s of throttle and starter
    assert all(_run(drive, 7.0, 9.0, running=False, speed=0.0))  # stays failed off the pedals
    assert _engine(drive, 9.0, running=True, speed=0.0) is False


def test_acc_a_stall_restarted_at_once_is_not_a_failure() -> None:
    drive = decode_acc()
    _run(drive, 0.0, 1.0, running=True, speed=80.0)
    assert not any(_run(drive, 1.0, 1.2, running=False, speed=54.0, gas=1.0))
    assert not any(_run(drive, 1.2, 3.0, running=True, speed=50.0, gas=1.0))


def test_acc_starting_the_engine_at_a_standstill_is_not_a_failure() -> None:
    drive = decode_acc()  # session start or pit box: the starter held for several seconds
    assert not any(_run(drive, 0.0, 6.0, running=False, speed=0.0, starter=True, gas=1.0))
    assert _engine(drive, 6.0, running=True, speed=0.0) is False
