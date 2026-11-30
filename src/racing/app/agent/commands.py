"""Runs the commands the GUI queues for the agent: typed messages, "say this", test callouts, stopping speech.

The GUI writes ``agent_commands`` rows; the agent's loop takes the new ones a few times a second.
A command finishes when its turn does, and its outcome is written back for the GUI to show.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from racing.app.agent.voice.base import Turn
from racing.app.harness import EventRecord

if TYPE_CHECKING:
    from racing.app.agent.engineer import RaceEngineerAgent

logger = logging.getLogger("racing.app.agent.commands")


class CommandDispatcher:
    def __init__(self, agent: RaceEngineerAgent) -> None:
        self.agent = agent

    async def poll(self) -> None:
        for command in self.agent.harness.take_commands():
            logger.info("GUI command %s: %s", command["kind"], command["payload"])
            try:
                await self._run(command)
            except Exception as exc:  # a bad command must not stop the engineer
                logger.warning("GUI command %s failed: %s", command["kind"], exc)
                self._complete(command, ok=False, result={"error": str(exc)})

    async def _run(self, command: dict[str, Any]) -> None:
        kind, payload = command["kind"], command["payload"]
        scheduler = self.agent.scheduler
        if kind == "text_message":
            text = str(payload.get("text") or "").strip()
            if not text:
                raise ValueError("The message is empty")
            self._complete_with_turn(command, await scheduler.submit_driver_text(text))
        elif kind == "say":
            text = str(payload.get("text") or "").strip()
            if not text:
                raise ValueError("Nothing to say")
            self._complete_with_turn(command, await scheduler.submit_say(text))
        elif kind == "test_callout":
            self._complete_with_turn(command, await scheduler.submit_fixed_callout(self._callout_event(payload)))
        elif kind == "cancel_speech":
            await self.agent.cancel_current()
            self._complete(command, ok=True, result={})
        else:
            raise ValueError(f"Unknown command: {kind}")

    def _callout_event(self, payload: dict[str, Any]) -> EventRecord:
        event_type = str(payload.get("event_type") or "")
        if event_type not in self.agent.policy.fixed_callout_types:
            raise ValueError(f"No fixed callout for '{event_type}'")
        return EventRecord(
            id=None, session_id=0, type=event_type, priority=1, lap=None,
            created_at=float(self.agent.harness.now()), payload=dict(payload.get("payload") or {}),
        )

    def _complete_with_turn(self, command: dict[str, Any], fut: asyncio.Future[Turn | None]) -> None:
        def done(f: asyncio.Future[Turn | None]) -> None:
            if f.cancelled():
                self._complete(command, ok=False, result={"error": "cancelled"})
            elif f.exception() is not None:
                self._complete(command, ok=False, result={"error": str(f.exception())})
            elif (turn := f.result()) is None:
                self._complete(command, ok=False, result={"error": "dropped before it was spoken"})
            else:
                self._complete(command, ok=not turn.cancelled,
                               result={"text_out": turn.text_out, "cancelled": turn.cancelled})

        fut.add_done_callback(done)

    def _complete(self, command: dict[str, Any], *, ok: bool, result: dict[str, Any]) -> None:
        try:
            self.agent.harness.complete_command(int(command["id"]), ok=ok, result=result)
        except Exception:
            logger.exception("Failed to record the outcome of GUI command %s", command["id"])
