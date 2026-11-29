"""SessionUidTracker: uid per session key, restarts and continuing keys."""

from __future__ import annotations

from racing.sampler.decoders.components.session_uid import SessionUidTracker


class _LapTracker(SessionUidTracker[int]):
    _laps: int | None = None

    def is_restart(self, laps: int) -> bool:
        return self._laps is not None and laps < self._laps

    def continues(self, old: tuple, new: tuple) -> bool:
        return {old[-1], new[-1]} == {"formation", "race"}

    def observe(self, laps: int) -> None:
        self._laps = laps


def test_same_key_keeps_the_uid_and_a_restart_or_new_key_changes_it() -> None:
    t = _LapTracker("g")
    first = t.update(("track", "race"), 0, ts=1.0)
    assert t.update(("track", "race"), 1, ts=2.0) == first
    restarted = t.update(("track", "race"), 0, ts=3.0)
    assert restarted != first
    assert t.update(("other", "race"), 0, ts=4.0) not in (first, restarted)


def test_a_continuing_key_change_keeps_the_uid() -> None:
    t = _LapTracker("g")
    uid = t.update(("track", "formation"), 0, ts=1.0)
    assert t.update(("track", "race"), 0, ts=2.0) == uid


def test_uid_depends_on_the_start_time() -> None:
    assert _LapTracker("g").update(("k",), 0, ts=1.0) != _LapTracker("g").update(("k",), 0, ts=2.0)
