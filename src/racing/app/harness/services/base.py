"""TelemetryService: what every harness service shares.

``_read`` is the guard each tool starts with: an active session, a game that provides the
field (a capability name, or a test over the capabilities), a domain snapshot that holds it. It returns the state with the session, the effective
capabilities and the telemetry health, or the ToolResult saying why the data is unavailable.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from racing.app.harness.records import ToolResult
from racing.app.harness.repositories.base import RaceRepository, SessionRecord
from racing.app.harness.services.health import enrich_capabilities, telemetry_health
from racing.common.canonical import DomainName, Provenance

S = TypeVar("S")


@dataclass(frozen=True)
class DomainRead(Generic[S]):
    session: SessionRecord
    state: S
    caps: dict[str, Provenance]
    health: dict[str, Any]
    now: float


class TelemetryService:
    def __init__(
        self,
        repo: RaceRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._stale_threshold_s = float(stale_threshold_s)

    def _health(self, now: float, updated_at: float | None = None) -> dict[str, Any]:
        return telemetry_health(self._repo, now, self._stale_threshold_s, updated_at)

    def _read(
        self,
        domain: DomainName,
        *,
        capability: str | Callable[[dict[str, Provenance]], bool],
        unsupported: str,
        missing: str,
        ready: Callable[[Any], bool] = lambda _state: True,
    ) -> DomainRead[Any] | ToolResult:
        session = self._repo.active_session()
        if session is None:
            return ToolResult.unavailable("No active telemetry session")
        now = self._clock()
        caps = enrich_capabilities(session.capabilities)
        provided = (
            capability(caps) if callable(capability) else caps.get(capability, Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE
        )
        if not provided:
            return ToolResult.unavailable(unsupported, data_age=self._health(now)["data_age_s"])
        snap = self._repo.current(domain, session.id)
        if snap is None or snap.state is None or not ready(snap.state):
            updated_at = snap.updated_at if snap is not None else None
            return ToolResult.unavailable(missing, data_age=self._health(now, updated_at)["data_age_s"])
        return DomainRead(session=session, state=snap.state, caps=caps, health=self._health(now, snap.updated_at), now=now)
