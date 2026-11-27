"""OpenAI Realtime API WebSocket RealtimeBackend implementation."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from urllib.parse import urlencode

from racing.app.agent.voice.realtime.base import RealtimeBackend

logger = logging.getLogger("racing.app.agent.voice.openai")


class OpenAIRealtimeBackend(RealtimeBackend):
    """OpenAI Realtime API WebSocket backend supporting PTT and server-VAD no-PTT modes."""

    provider_schema: str = "openai_realtime"
    input_sample_rate_hz: int = 24000
    output_sample_rate_hz: int = 24000

    _DEFAULT_WS_BASE = "wss://api.openai.com/v1/realtime"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tool_triggered_in_response: bool = False

    def _build_ws_url_and_headers(self) -> tuple[str, dict[str, str]]:
        if self.config.endpoint:
            headers = (
                {"Authorization": f"Bearer {self.config.api_key}"}
                if self.config.api_key
                else {}
            )
            return self.config.endpoint, headers
        if not self.config.api_key:
            raise RuntimeError(
                "voice.realtime.openai.api_key is required in config.yaml for OpenAIRealtimeBackend"
            )
        query = urlencode({"model": self.config.model})
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }
        return f"{self._DEFAULT_WS_BASE}?{query}", headers

    async def _send_session_setup(self) -> None:
        self._tool_triggered_in_response = False
        turn_detection: dict[str, Any] | None = (
            None
            if self.ptt_enabled
            else {
                "type": "server_vad",
                "create_response": True,
                "interrupt_response": True,
            }
        )
        input_audio: dict[str, Any] = {
            "format": {"type": "audio/pcm", "rate": self.input_sample_rate_hz},
            "transcription": {"model": "gpt-4o-mini-transcribe"},
            "turn_detection": turn_detection,
        }
        output_audio: dict[str, Any] = {
            "format": {"type": "audio/pcm", "rate": self.output_sample_rate_hz},
        }
        if self.config.voice:
            output_audio["voice"] = self.config.voice

        session_cfg: dict[str, Any] = {
            "type": "realtime",
            "model": self.config.model,
            "instructions": self._system_prompt,
            "output_modalities": ["audio"],
            "audio": {
                "input": input_audio,
                "output": output_audio,
            },
        }
        if self._tools:
            session_cfg["tools"] = self._tools

        logger.debug(
            "Sending OpenAI session.update (model=%s, ptt=%s, voice=%s, tools=%d)",
            self.config.model,
            self.ptt_enabled,
            self.config.voice,
            len(self._tools),
        )
        await self._send_json({"type": "session.update", "session": session_cfg})

    async def _send_turn_start(self) -> None:
        logger.debug("Sending OpenAI input_audio_buffer.clear")
        await self._send_json({"type": "input_audio_buffer.clear"})

    async def _send_audio_chunk(self, pcm_bytes: bytes, sample_rate_hz: int) -> None:
        if not pcm_bytes:
            return
        logger.debug("Sending OpenAI input_audio_buffer.append (%d bytes)", len(pcm_bytes))
        b64 = base64.b64encode(pcm_bytes).decode("ascii")
        await self._send_json({"type": "input_audio_buffer.append", "audio": b64})

    async def _send_turn_end(self) -> None:
        logger.debug("Sending OpenAI input_audio_buffer.commit + response.create")
        await self._send_json({"type": "input_audio_buffer.commit"})
        await self._send_json({"type": "response.create"})

    async def _inject_context_text(self, text: str, *, respond: bool) -> None:
        logger.debug("Sending OpenAI conversation.item.create (respond=%s, chars=%d)", respond, len(text))
        await self._send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        if respond:
            await self._send_json({"type": "response.create"})

    async def _send_cancel(self) -> None:
        self._tool_triggered_in_response = False
        logger.debug("Sending OpenAI response.cancel")
        await self._send_json({"type": "response.cancel"})

    async def _handle_server_message(self, msg: dict[str, Any]) -> None:
        msg_type = str(msg.get("type", ""))
        logger.debug("Received OpenAI message type=%s", msg_type)
        if msg_type == "error":
            logger.error("OpenAI Realtime error: %s", msg.get("error", msg))
            raise RuntimeError(f"OpenAI Realtime error: {msg.get('error', msg)}")

        if msg_type == "session.updated":
            self._mark_setup_complete()
            return

        if msg_type == "input_audio_buffer.speech_started":
            if not self.ptt_enabled:
                logger.info("OpenAI server VAD detected speech_started (barge-in)")
                self._handle_barge_in(mark_cancelled=False)
            return

        if msg_type == "conversation.item.input_audio_transcription.completed":
            transcript = str(msg.get("transcript", ""))
            if transcript:
                self._record_input_transcript(transcript)
            return

        if msg_type in {"response.output_audio.delta", "response.audio.delta"}:
            delta = msg.get("delta")
            if delta:
                pcm = base64.b64decode(str(delta))
                self._record_output_audio(pcm)
            return

        if msg_type in {
            "response.output_audio_transcript.delta",
            "response.audio_transcript.delta",
            "response.output_text.delta",
            "response.text.delta",
        }:
            delta = msg.get("delta")
            if delta:
                self._record_output_text(str(delta))
            return

        if msg_type == "response.function_call_arguments.done":
            if self._should_ignore_server_response():
                logger.debug("Ignoring stale OpenAI tool call after cancelled PTT turn")
                return
            call_id = str(msg.get("call_id", ""))
            name = str(msg.get("name", ""))
            raw_args = msg.get("arguments", "{}")
            if isinstance(raw_args, str):
                args = json.loads(raw_args) if raw_args.strip() else {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}

            result, _elapsed = self._execute_tool(name, args)
            self._tool_triggered_in_response = True
            await self._send_json(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps(result.to_dict()),
                    },
                }
            )
            await self._send_json({"type": "response.create"})
            return

        if msg_type == "response.done":
            resp_obj = msg.get("response")
            status = resp_obj.get("status") if isinstance(resp_obj, dict) else None
            if status == "cancelled":
                self._tool_triggered_in_response = False
                self._handle_barge_in(mark_cancelled=True)
                self._complete_active_turn()
                return
            if self._tool_triggered_in_response:
                self._tool_triggered_in_response = False
                return
            self._complete_active_turn()
