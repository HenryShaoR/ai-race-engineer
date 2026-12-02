"""Gemini Live API (BidiGenerateContent) RealtimeBackend implementation."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from urllib.parse import urlencode

from racing.app.agent.voice.realtime.base import RealtimeBackend
from racing.app.harness import ToolSchema
from racing.common.gemini_schema import sanitize_gemini_function_declarations

logger = logging.getLogger("racing.app.agent.voice.gemini")



class GeminiLiveBackend(RealtimeBackend):
    """Gemini Multimodal Live WebSocket backend supporting PTT and server-VAD no-PTT modes."""

    provider_schema: str = ToolSchema.GEMINI
    input_sample_rate_hz: int = 16000
    output_sample_rate_hz: int = 24000

    _DEFAULT_WS_BASE = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )

    def _build_ws_url_and_headers(self) -> tuple[str, dict[str, str]]:
        if self.config.endpoint:
            return self.config.endpoint, {}
        if not self._api_key:
            raise RuntimeError(
                "voice.providers.gemini.api_key is required in config.yaml for GeminiLiveBackend"
            )
        query = urlencode({"key": self._api_key})
        return f"{self._DEFAULT_WS_BASE}?{query}", {}

    async def _send_session_setup(self) -> None:
        model_name = (
            self.config.model
            if self.config.model.startswith("models/")
            else f"models/{self.config.model}"
        )
        generation_config: dict[str, Any] = {"responseModalities": ["AUDIO"]}
        voice_name = self.config.voice or "Orus"
        generation_config["speechConfig"] = {
            "voiceConfig": {
                "prebuiltVoiceConfig": {"voiceName": voice_name},
            }
        }

        setup_payload: dict[str, Any] = {
            "model": model_name,
            "generationConfig": generation_config,
            "systemInstruction": {"parts": [{"text": self._system_prompt}]},
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "realtimeInputConfig": {
                "automaticActivityDetection": {
                    "disabled": self.ptt_enabled,
                }
            },
        }
        if self._tools:
            setup_payload["tools"] = [
                {"functionDeclarations": sanitize_gemini_function_declarations(self._tools)}
            ]

        logger.debug(
            "Sending Gemini setup (model=%s, ptt=%s, voice=%s, tools=%d)",
            model_name,
            self.ptt_enabled,
            self.config.voice,
            len(self._tools),
        )
        await self._send_json({"setup": setup_payload})

    async def _send_turn_start(self) -> None:
        logger.debug("Sending Gemini realtimeInput.activityStart")
        await self._send_json({"realtimeInput": {"activityStart": {}}})

    async def _send_audio_chunk(self, pcm_bytes: bytes, sample_rate_hz: int) -> None:
        if not pcm_bytes:
            return
        logger.debug("Sending Gemini audio chunk (%d bytes, %dHz)", len(pcm_bytes), int(sample_rate_hz))
        b64 = base64.b64encode(pcm_bytes).decode("ascii")
        await self._send_json(
            {
                "realtimeInput": {
                    "audio": {
                        "mimeType": f"audio/pcm;rate={int(sample_rate_hz)}",
                        "data": b64,
                    }
                }
            }
        )

    async def _send_turn_end(self) -> None:
        logger.debug("Sending Gemini realtimeInput.activityEnd")
        await self._send_json({"realtimeInput": {"activityEnd": {}}})

    async def _inject_context_text(self, text: str, *, respond: bool) -> None:
        logger.debug("Sending Gemini clientContent (turnComplete=%s, chars=%d)", respond, len(text))
        await self._send_json(
            {
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": text}]}],
                    "turnComplete": respond,
                }
            }
        )

    async def _send_cancel(self) -> None:
        # Gemini Live ends/interrupts model output via session reconnect when cancelling an in-flight PTT turn.
        if self._ptt_enabled and self.turns.active is not None and not self._stopped:
            logger.info("Cancelling in-flight Gemini PTT turn; marking session for clean reconnect")
            self._mark_resync_needed()
        return None

    async def _handle_server_message(self, msg: dict[str, Any]) -> None:
        logger.debug("Received Gemini message keys=%s", list(msg.keys()))
        if "error" in msg:
            logger.error("Gemini Live error: %s", msg["error"])
            raise RuntimeError(f"Gemini Live error: {msg['error']}")
        if "setupComplete" in msg:
            self._mark_setup_complete()
        if "goAway" in msg:
            logger.warning("Gemini Live sent goAway (%s); marking session for resync", msg["goAway"])
            self._mark_resync_needed()
        tool_call = msg.get("toolCall")
        if isinstance(tool_call, dict):
            if self.turns.ignore_response():
                logger.debug("Ignoring stale Gemini toolCall after cancelled PTT turn")
                return
            await self._on_tool_call(tool_call)
        server_content = msg.get("serverContent")
        if isinstance(server_content, dict):
            self._on_server_content(server_content)

    async def _on_tool_call(self, tool_call: dict[str, Any]) -> None:
        """Run every function call and send the results back; the model answers in a follow-up turn."""
        responses: list[dict[str, Any]] = []
        for call in tool_call.get("functionCalls", []):
            if not isinstance(call, dict):
                continue
            name = str(call.get("name", ""))
            raw_args = call.get("args") or {}
            if isinstance(raw_args, str):
                args = json.loads(raw_args) if raw_args.strip() else {}
            else:
                args = raw_args if isinstance(raw_args, dict) else {}
            result, _elapsed = self.turns.execute_tool(name, args)
            responses.append({"id": str(call.get("id", "")), "name": name, "response": {"output": result.to_dict()}})
        if responses:
            self.turns.tool_followup_pending = True
            await self._send_json({"toolResponse": {"functionResponses": responses}})

    def _on_server_content(self, content: dict[str, Any]) -> None:
        if content.get("interrupted"):
            self.turns.barge_in(mark_cancelled=self.ptt_enabled)
        input_tx = content.get("inputTranscription")
        if isinstance(input_tx, dict) and input_tx.get("text"):
            self.turns.record_input_transcript(str(input_tx["text"]))
        output_tx = content.get("outputTranscription")
        if isinstance(output_tx, dict) and output_tx.get("text"):
            self.turns.reset_followup()
            self.turns.record_output_text(str(output_tx["text"]))
        model_turn = content.get("modelTurn")
        if isinstance(model_turn, dict):
            self._on_model_turn(model_turn.get("parts", []))
        if content.get("turnComplete"):
            self._on_turn_complete()

    def _on_model_turn(self, parts: list[Any]) -> None:
        parts = [part for part in parts if isinstance(part, dict)]
        if any(part.get("text") or _audio_data(part) for part in parts):
            self.turns.reset_followup()  # the model is answering: no longer waiting after a tool call
        for part in parts:
            if part.get("text"):
                self.turns.record_output_text(str(part["text"]))
            data = _audio_data(part)
            if data:
                self.turns.record_output_audio(base64.b64decode(str(data)))

    def _on_turn_complete(self) -> None:
        if self.turns.tool_followup_pending:
            # Gemini ends the turn that made the tool call; the answer comes in the next one.
            logger.debug("Ignoring intermediate Gemini turnComplete after toolResponse; awaiting follow-up")
            self.turns.tool_followup_pending = False
            if self.turns.active is not None:
                self.turns.arm_followup_timeout(self.turns.active)
            return
        self.turns.complete()


def _audio_data(part: dict[str, Any]) -> Any:
    """The base64 audio of a model-turn part (inline data with an audio or no MIME type), else None."""
    inline = part.get("inlineData")
    if not isinstance(inline, dict) or not inline.get("data"):
        return None
    mime = str(inline.get("mimeType", "")).strip().lower()
    return inline["data"] if not mime or mime.startswith("audio/") else None
