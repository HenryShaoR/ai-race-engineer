"""Gemini Live API (BidiGenerateContent) RealtimeBackend implementation."""

from __future__ import annotations

import base64
from copy import deepcopy
import json
import logging
from typing import Any, Mapping
from urllib.parse import urlencode

from racing.app.agent.voice.realtime.base import RealtimeBackend

logger = logging.getLogger("racing.app.agent.voice.gemini")

_GEMINI_ALLOWED_SCHEMA_KEYS = frozenset(
    {"type", "format", "description", "nullable", "enum", "properties", "required", "items"}
)


def _sanitize_gemini_schema(node: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key in _GEMINI_ALLOWED_SCHEMA_KEYS:
        if key not in node:
            continue
        val = node[key]
        if key == "type" and isinstance(val, str):
            cleaned[key] = val.upper()
        elif key == "properties" and isinstance(val, Mapping):
            sub_props = {
                str(prop_name): _sanitize_gemini_schema(prop_schema)
                for prop_name, prop_schema in val.items()
                if isinstance(prop_schema, Mapping)
            }
            if sub_props:
                cleaned[key] = sub_props
        elif key == "items" and isinstance(val, Mapping):
            cleaned[key] = _sanitize_gemini_schema(val)
        elif key == "required" and isinstance(val, list):
            req = [str(item) for item in val]
            if req:
                cleaned[key] = req
        else:
            cleaned[key] = deepcopy(val)

    hints: list[str] = []
    if "default" in node:
        hints.append(f"default: {node['default']}")
    if "minimum" in node:
        hints.append(f"min: {node['minimum']}")
    if "maximum" in node:
        hints.append(f"max: {node['maximum']}")
    if hints:
        desc = str(cleaned.get("description", "")).strip()
        hint_text = "(" + ", ".join(hints) + ")"
        cleaned["description"] = f"{desc} {hint_text}".strip()
    return cleaned


def _sanitize_gemini_function_declarations(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized_tools: list[dict[str, Any]] = []
    for raw in tools:
        decl = deepcopy(raw)
        params = decl.pop("parameters", None)
        if isinstance(params, Mapping):
            cleaned = _sanitize_gemini_schema(params)
            if cleaned.get("properties"):
                decl["parameters"] = cleaned
        sanitized_tools.append(decl)
    return sanitized_tools


class GeminiLiveBackend(RealtimeBackend):
    """Gemini Multimodal Live WebSocket backend supporting PTT and server-VAD no-PTT modes."""

    provider_schema: str = "gemini"
    input_sample_rate_hz: int = 16000
    output_sample_rate_hz: int = 24000

    _DEFAULT_WS_BASE = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )

    def _build_ws_url_and_headers(self) -> tuple[str, dict[str, str]]:
        if self.config.endpoint:
            return self.config.endpoint, {}
        if not self.config.api_key:
            raise RuntimeError(
                "voice.realtime.gemini.api_key is required in config.yaml for GeminiLiveBackend"
            )
        query = urlencode({"key": self.config.api_key})
        return f"{self._DEFAULT_WS_BASE}?{query}", {}

    async def _send_session_setup(self) -> None:
        model_name = (
            self.config.model
            if self.config.model.startswith("models/")
            else f"models/{self.config.model}"
        )
        generation_config: dict[str, Any] = {"responseModalities": ["AUDIO"]}
        if self.config.voice:
            generation_config["speechConfig"] = {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": self.config.voice},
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
                {"functionDeclarations": _sanitize_gemini_function_declarations(self._tools)}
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
        if self._ptt_enabled and self._active_turn is not None and not self._stopped:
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
            if self._should_ignore_server_response():
                logger.debug("Ignoring stale Gemini toolCall after cancelled PTT turn")
                return
            responses: list[dict[str, Any]] = []
            for call in tool_call.get("functionCalls", []):
                if not isinstance(call, dict):
                    continue
                call_id = str(call.get("id", ""))
                name = str(call.get("name", ""))
                raw_args = call.get("args") or {}
                if isinstance(raw_args, str):
                    args = json.loads(raw_args) if raw_args.strip() else {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = {}
                result, _elapsed = self._execute_tool(name, args)
                responses.append(
                    {
                        "id": call_id,
                        "name": name,
                        "response": {"output": result.to_dict()},
                    }
                )
            if responses:
                self._tool_followup_pending = True
                await self._send_json({"toolResponse": {"functionResponses": responses}})

        server_content = msg.get("serverContent")
        if not isinstance(server_content, dict):
            return

        if server_content.get("interrupted"):
            self._handle_barge_in(mark_cancelled=self.ptt_enabled)

        input_tx = server_content.get("inputTranscription")
        if isinstance(input_tx, dict) and input_tx.get("text"):
            self._record_input_transcript(str(input_tx["text"]))

        output_tx = server_content.get("outputTranscription")
        if isinstance(output_tx, dict) and output_tx.get("text"):
            self._tool_followup_pending = False
            self._cancel_tool_followup_timer()
            self._record_output_text(str(output_tx["text"]))

        model_turn = server_content.get("modelTurn")
        if isinstance(model_turn, dict):
            parts = model_turn.get("parts", [])
            has_model_output = any(
                isinstance(part, dict)
                and (
                    bool(part.get("text"))
                    or (
                        isinstance(part.get("inlineData"), dict)
                        and bool(part["inlineData"].get("data"))
                        and (
                            not str(part["inlineData"].get("mimeType", "")).strip()
                            or str(part["inlineData"].get("mimeType", "")).lower().startswith("audio/")
                        )
                    )
                )
                for part in parts
            )
            if has_model_output:
                self._tool_followup_pending = False
                self._cancel_tool_followup_timer()
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("text"):
                    self._record_output_text(str(part["text"]))
                inline = part.get("inlineData")
                if isinstance(inline, dict) and inline.get("data"):
                    mime = str(inline.get("mimeType", "")).lower()
                    if not mime or mime.startswith("audio/"):
                        pcm = base64.b64decode(str(inline["data"]))
                        self._record_output_audio(pcm)

        if server_content.get("turnComplete"):
            if self._tool_followup_pending:
                logger.debug(
                    "Ignoring intermediate Gemini turnComplete after toolResponse; awaiting follow-up"
                )
                self._tool_followup_pending = False
                if self._active_turn is not None:
                    self._arm_tool_followup_timeout(self._active_turn)
                return
            self._complete_active_turn()
