"""RuleDriver: feeds frames to one EventRule the way the EventSink does."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, SessionState
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


def frame(ts: float, game_id: str = "f1_25", **domains: object) -> CanonicalFrame:
    """A frame at ``ts`` in a ``game_id`` session with the given domains."""
    return CanonicalFrame(timestamp_s=ts, session=SessionState(game_id=game_id, session_uid="1"), **domains)


class RuleDriver:
    """Calls ``observe`` with a context: the first frame starts a session."""

    def __init__(self, rule: EventRule) -> None:
        self.rule = rule
        self._started = False

    def __call__(self, f: CanonicalFrame, *, new_session: bool = False,
                 rewind_to: float | None = None) -> list[EmittedEvent]:
        ctx = FrameContext(
            session_changed=new_session or not self._started,
            rewound=rewind_to is not None,
            rewind_to_game_time_s=rewind_to,
        )
        self._started = True
        return self.rule.observe(f, ctx)

    def run(self, frames: list[CanonicalFrame]) -> list[EmittedEvent]:
        return [ev for f in frames for ev in self(f)]
