"""Follows the database and pushes what changed to every connected browser.

``LivePoller.poll`` (one DB read pass, run on the DB thread) turns new rows into messages:

- ``session``: the active session changed, or the sampler restarted (its ``current_state.seq``
  counter went backwards); clients drop what they hold and start over;
- ``session_info``: the same session's row changed (it ended, or its track or type arrived);
  clients update it and keep everything else. Without it a client would think a finished
  session was still open and call it live whenever the sampler hears from the game;
- ``state``: changed domains, at most at each domain's rate (a change held back by the rate is
  sent once the window has passed, so the latest value always arrives);
- ``heartbeat`` (on change and every second), ``event`` and ``turn``;
- ``agent_status`` (each time the agent publishes it) and ``decision`` (what it did with an event).

``LiveHub`` runs the poller and fans messages out to ``LiveClient``s. A client keeps only the
newest value of each domain, so a slow client skips intermediate frames instead of falling behind.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections import deque
from typing import Any, Callable

from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.app.harness.repositories.history import SqliteHistoryRepository
from racing.gui.dbaccess import DbAccess

logger = logging.getLogger("racing.gui.live")

# Maximum push rate per domain (Hz); domains not listed go out at the poll rate.
DOMAIN_RATE_HZ: dict[str, float] = {
    "own_car": 20.0, "fuel": 5.0, "tyres": 5.0, "flags": 5.0, "standings": 4.0, "weather": 1.0, "session": 1.0,
}
HEARTBEAT_EVERY_S = 1.0
RECENT_EVENTS = 50
RECENT_TURNS = 30
RECENT_DECISIONS = 200

# Which subscription topic each message type belongs to (None = sent to every client).
_TOPIC_BY_TYPE: dict[str, str | None] = {
    "session": None, "session_info": None, "heartbeat": None, "profile": None, "state": "state", "event": "events", "turn": "turns", "proc": "proc",
    "agent_status": "agent", "decision": "agent",
}


class LivePoller:
    """Database cursor state for the live stream; not thread-safe (it runs on the DB thread)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._wall = wall
        self.session_id: int | None = None
        self._session_row: dict[str, Any] | None = None
        self._last_seq = -1
        self._event_cursor = 0
        self._turn_cursor = 0
        self._decision_cursor = 0
        self._agent_updated_at: float | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._sent_at: dict[str, float] = {}
        self._heartbeat: dict[str, Any] | None = None
        self._heartbeat_sent_at = float("-inf")

    def poll(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        repo = SqliteHistoryRepository(conn)
        agent = SqliteAgentStateRepository(conn)
        messages: list[dict[str, Any]] = []
        session = repo.latest_session()
        sid = session["id"] if session is not None else None
        if sid != self.session_id or (sid is not None and repo.max_seq(sid) < self._last_seq):
            self._reset(repo, agent, session)
            messages.append({"t": "session", "session": session})
        elif session != self._session_row:
            messages.append({"t": "session_info", "session": session})
        self._session_row = session
        messages += self._heartbeat_messages(repo)
        status = agent.status()
        if status is not None and status["updated_at"] != self._agent_updated_at:
            self._agent_updated_at = status["updated_at"]
            messages.append({"t": "agent_status", "status": status})
        if sid is None:
            return messages
        messages += self._state_messages(repo, sid)
        for ev in repo.events_since(self._event_cursor, sid):
            self._event_cursor = max(self._event_cursor, ev.id or 0)
            messages.append({"t": "event", "event": ev.to_dict()})
        for turn in repo.turns_since(self._turn_cursor, sid):
            self._turn_cursor = max(self._turn_cursor, turn.id or 0)
            messages.append({"t": "turn", "turn": turn.to_dict()})
        for decision in agent.decisions_since(self._decision_cursor, sid):
            self._decision_cursor = max(self._decision_cursor, decision["id"])
            messages.append({"t": "decision", "decision": decision})
        return messages

    def _reset(self, repo: SqliteHistoryRepository, agent: SqliteAgentStateRepository,
               session: dict[str, Any] | None) -> None:
        self.session_id = session["id"] if session is not None else None
        self._last_seq = -1
        self._pending.clear()
        self._sent_at.clear()
        if self.session_id is None:
            self._event_cursor = repo.max_id("events")
            self._turn_cursor = repo.max_id("conversation_turns")
            self._decision_cursor = agent.max_decision_id()
        else:
            self._event_cursor = repo.tail_cursor("events", self.session_id, RECENT_EVENTS)
            self._turn_cursor = repo.tail_cursor("conversation_turns", self.session_id, RECENT_TURNS)
            self._decision_cursor = agent.decision_tail_cursor(self.session_id, RECENT_DECISIONS)

    def _heartbeat_messages(self, repo: SqliteHistoryRepository) -> list[dict[str, Any]]:
        hb = repo.heartbeat()
        now = self._clock()
        changed = hb is not None and (self._heartbeat is None or hb["status"] != self._heartbeat["status"])
        if hb is None or not (changed or now - self._heartbeat_sent_at >= HEARTBEAT_EVERY_S):
            return []
        self._heartbeat, self._heartbeat_sent_at = hb, now
        return [{"t": "heartbeat", **hb, "age_s": round(max(0.0, self._wall() - hb["updated_at"]), 3)}]

    def _state_messages(self, repo: SqliteHistoryRepository, sid: int) -> list[dict[str, Any]]:
        for row in repo.current_rows(sid, self._last_seq):
            self._last_seq = max(self._last_seq, row["seq"])
            self._pending[row["domain"]] = row
        now = self._clock()
        due = {
            domain: row for domain, row in self._pending.items()
            if now - self._sent_at.get(domain, float("-inf")) >= 1.0 / DOMAIN_RATE_HZ.get(domain, 1000.0)
        }
        if not due:
            return []
        for domain in due:
            self._sent_at[domain] = now
            del self._pending[domain]
        return [{"t": "state", "sid": sid, "domains": due}]


def snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything a newly connected client needs before the stream: the session, state and recent history."""
    repo = SqliteHistoryRepository(conn)
    agent = SqliteAgentStateRepository(conn)
    session = repo.latest_session()
    if session is None:
        return {"session": None, "heartbeat": repo.heartbeat(), "domains": {}, "events": [], "turns": [],
                "agent_status": agent.status(), "decisions": []}
    sid = session["id"]
    events = repo.events_since(repo.tail_cursor("events", sid, RECENT_EVENTS), sid)
    turns = repo.turns_since(repo.tail_cursor("conversation_turns", sid, RECENT_TURNS), sid)
    return {
        "session": session,
        "heartbeat": repo.heartbeat(),
        "domains": {row["domain"]: row for row in repo.current_rows(sid)},
        "events": [ev.to_dict() for ev in events],
        "turns": [turn.to_dict() for turn in turns],
        "agent_status": agent.status(),
        "decisions": agent.recent_decisions(sid, RECENT_DECISIONS),
    }


class LiveClient:
    """One browser connection's outbox: latest state per domain plus a bounded message queue."""

    def __init__(self, max_queue: int = 2000) -> None:
        self.topics: set[str] = set()
        self._state: dict[str, dict[str, Any]] = {}
        self._state_sid: int | None = None
        self._queue: deque[dict[str, Any]] = deque(maxlen=max_queue)
        self._ready = asyncio.Event()

    def send_first(self, msg: dict[str, Any]) -> None:
        """Queue ``msg`` ahead of everything else (the ``hello`` snapshot after a subscription).

        Set ``topics`` before taking the snapshot: whatever arrives meanwhile stays queued behind
        it, so nothing is missed (clients drop events and turns they already have, by id).
        """
        self._queue.appendleft(msg)
        self._ready.set()

    def wants(self, msg: dict[str, Any]) -> bool:
        kind = msg["t"]
        if kind == "log":
            return f"log:{msg['proc']}" in self.topics
        topic = _TOPIC_BY_TYPE.get(kind)
        return topic is None or topic in self.topics

    def offer(self, msg: dict[str, Any]) -> None:
        if not self.wants(msg):
            return
        if msg["t"] == "state":
            if msg["sid"] != self._state_sid:
                self._state.clear()
            self._state_sid = msg["sid"]
            self._state.update(msg["domains"])
        else:
            if msg["t"] == "session":
                self._state.clear()  # state from the previous session must not follow the reset
            self._queue.append(msg)
        self._ready.set()

    async def next_batch(self) -> list[dict[str, Any]]:
        """Wait for messages; queued ones first (a session reset precedes the new session's state)."""
        await self._ready.wait()
        self._ready.clear()
        batch = list(self._queue)
        self._queue.clear()
        if self._state:
            batch.append({"t": "state", "sid": self._state_sid, "domains": self._state})
            self._state = {}
        return batch


class LiveHub:
    """Polls the database at ``interval_s`` and publishes to every client."""

    def __init__(self, db: DbAccess, *, interval_s: float = 0.05,
                 poller_factory: Callable[[], LivePoller] = LivePoller) -> None:
        self.db = db
        self.interval_s = interval_s
        self.clients: set[LiveClient] = set()
        self._poller_factory = poller_factory
        self._poller = poller_factory()
        self._poller_profile = db.profile
        self._on_tick: list[Callable[[], None]] = []

    def add_tick_callback(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the event loop after every poll (the supervisor's log flush)."""
        self._on_tick.append(fn)

    def publish(self, msg: dict[str, Any]) -> None:
        for client in self.clients:
            client.offer(msg)

    async def poll_once(self) -> None:
        if self.db.profile != self._poller_profile:
            self._poller, self._poller_profile = self._poller_factory(), self.db.profile
            self.publish({"t": "profile", "db_profile": self.db.profile, "db_path": str(self.db.path)})
        poller, profile = self._poller, self._poller_profile
        for msg in await self.db.run(poller.poll, profile=profile):
            self.publish(msg)

    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.poll_once()
            except sqlite3.Error:
                logger.exception("Live poll failed")
            for fn in self._on_tick:
                fn()
            await asyncio.sleep(max(0.0, self.interval_s - (time.monotonic() - started)))
