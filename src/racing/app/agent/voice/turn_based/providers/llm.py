"""Concrete Level 1, 2 & 3 streaming LLMClient providers (Gemini and OpenAI via aiohttp)."""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any, AsyncIterator, Mapping, Sequence

from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import LLMClient, StreamChunk, TextDelta, ToolCall
from racing.app.agent.voice.turn_based.providers.http import (
    BaseAiohttpClient,
    SessionFactory,
    iter_sse_data,
    pcm16_to_wav_bytes,
)
from racing.common.gemini_schema import sanitize_gemini_function_declarations

logger = logging.getLogger("racing.app.agent.voice.turn_based.llm")

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_GPT_VERSION_RE = re.compile(r"^gpt-(\d+)(?:\.(\d+))?")


def _needs_reasoning_effort_none(model: str) -> bool:
    """Return True for OpenAI GPT-5.6+ models that require reasoning_effort='none' with tools."""
    match = _GPT_VERSION_RE.match(model.strip().lower())
    if not match:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor) >= (5, 6)


class GeminiLLMClient(BaseAiohttpClient, LLMClient):
    """Streaming Gemini REST generateContent LLMClient (Level 1 text & Level 2 audio-in + tools)."""

    provider_schema: str = "gemini"
    accepts_audio: bool = False
    emits_audio: bool = False

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = "gemini-3.8-flash",
        accepts_audio: bool = False,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model
        self.accepts_audio = bool(accepts_audio)
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.base_url = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        self.endpoint = endpoint

    def _url(self) -> str:
        if self.endpoint:
            return self.endpoint
        model_id = self.model.removeprefix("models/")
        return f"{self.base_url}/models/{model_id}:streamGenerateContent?alt=sse"

    @staticmethod
    def _convert_messages(  # noqa: C901
        messages: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        system_texts: list[str] = []
        contents: list[dict[str, Any]] = []

        for msg in messages:
            role = str(msg.get("role", "user")).lower()
            content = str(msg.get("content") or "")

            if role == "system":
                if content.strip():
                    system_texts.append(content.strip())
                continue

            if role == "user":
                audio_in = msg.get("audio_in")
                if isinstance(audio_in, (bytes, bytearray)) and audio_in:
                    sample_rate_hz = int(msg.get("sample_rate_hz") or 16000)
                    wav_bytes = pcm16_to_wav_bytes(
                        bytes(audio_in), sample_rate_hz=sample_rate_hz
                    )
                    b64_wav = base64.b64encode(wav_bytes).decode("ascii")
                    user_parts: list[dict[str, Any]] = []
                    if content.strip():
                        user_parts.append({"text": content})
                    user_parts.append(
                        {"inlineData": {"mimeType": "audio/wav", "data": b64_wav}}
                    )
                    contents.append({"role": "user", "parts": user_parts})
                else:
                    contents.append({"role": "user", "parts": [{"text": content}]})
                continue

            if role == "assistant":
                parts: list[dict[str, Any]] = []
                if content:
                    parts.append({"text": content})
                for tc in msg.get("tool_calls") or ():
                    tc_part: dict[str, Any] = {
                        "functionCall": {
                            "name": str(tc["name"]),
                            "args": dict(tc.get("arguments") or {}),
                        }
                    }
                    if tc.get("thought_signature"):
                        tc_part["thoughtSignature"] = str(tc["thought_signature"])
                    parts.append(tc_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue

            if role == "tool":
                raw_resp = msg.get("content", "")
                try:
                    parsed = json.loads(raw_resp) if isinstance(raw_resp, str) else raw_resp
                except json.JSONDecodeError:
                    parsed = {"result": str(raw_resp)}
                if not isinstance(parsed, dict):
                    parsed = {"result": parsed}
                part = {
                    "functionResponse": {
                        "name": str(msg.get("name", "")),
                        "response": {"output": parsed},
                    }
                }
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and all("functionResponse" in p for p in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})

        sys_inst = (
            {"parts": [{"text": "\n\n".join(system_texts)}]}
            if system_texts
            else None
        )
        return sys_inst, contents

    async def stream(  # noqa: C901
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        if not self.api_key and not self.endpoint:
            raise RuntimeError(
                "voice.providers.gemini.api_key is required in config.yaml for GeminiLLMClient"
            )
        system_instruction, contents = self._convert_messages(messages)
        payload: dict[str, Any] = {"contents": contents}
        if system_instruction is not None:
            payload["systemInstruction"] = system_instruction
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": sanitize_gemini_function_declarations(
                        [dict(t) for t in tools]
                    )
                }
            ]
        gen_cfg: dict[str, Any] = {}
        if self.temperature is not None:
            gen_cfg["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            gen_cfg["maxOutputTokens"] = int(self.max_output_tokens)
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key

        call_seq = 0
        session = await self._get_session()
        async with session.post(self._url(), json=payload, headers=headers) as resp:
            if resp.status >= 400:
                err_text = await resp.text()
                raise RuntimeError(f"Gemini LLM error ({resp.status}): {err_text}")
            async for raw_data in iter_sse_data(resp.content):
                if not raw_data or raw_data == "[DONE]":
                    continue
                event = json.loads(raw_data)
                if "error" in event:
                    raise RuntimeError(f"Gemini LLM stream error: {event['error']}")
                for cand in event.get("candidates") or ():
                    content_obj = cand.get("content") or {}
                    for part in content_obj.get("parts") or ():
                        if not isinstance(part, dict):
                            continue
                        if part.get("thought"):
                            continue
                        text = part.get("text")
                        if text:
                            yield TextDelta(text=str(text))
                        fc = part.get("functionCall")
                        if isinstance(fc, dict) and fc.get("name"):
                            call_seq += 1
                            raw_args = fc.get("args") or {}
                            args = raw_args if isinstance(raw_args, dict) else {}
                            thought_sig = part.get("thoughtSignature")
                            yield ToolCall(
                                id=str(fc.get("id") or f"gemini_call_{call_seq}"),
                                name=str(fc["name"]),
                                arguments=args,
                                thought_signature=str(thought_sig) if thought_sig else None,
                            )


class OpenAILLMClient(BaseAiohttpClient, LLMClient):
    """Streaming OpenAI Chat Completions LLMClient (Level 1 text, Level 2 audio-in, Level 3 audio-out)."""

    provider_schema: str = "openai"
    accepts_audio: bool = False
    emits_audio: bool = False
    output_sample_rate_hz: int = 24000

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = "gpt-6-luna",
        accepts_audio: bool = False,
        emits_audio: bool = False,
        voice: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model
        self.accepts_audio = bool(accepts_audio)
        self.emits_audio = bool(emits_audio)
        self.voice = voice or "cedar"
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.base_url = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self.endpoint = endpoint
        self._force_reasoning_effort_none = _needs_reasoning_effort_none(model)

    def _url(self) -> str:
        return self.endpoint or f"{self.base_url}/chat/completions"

    @staticmethod
    def _convert_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role", "user")).lower()
            if role == "system":
                converted.append({"role": role, "content": str(msg.get("content") or "")})
            elif role == "user":
                audio_in = msg.get("audio_in")
                content_text = str(msg.get("content") or "")
                if isinstance(audio_in, (bytes, bytearray)) and audio_in:
                    sample_rate_hz = int(msg.get("sample_rate_hz") or 16000)
                    wav_bytes = pcm16_to_wav_bytes(
                        bytes(audio_in), sample_rate_hz=sample_rate_hz
                    )
                    b64_wav = base64.b64encode(wav_bytes).decode("ascii")
                    content_parts: list[dict[str, Any]] = []
                    if content_text.strip():
                        content_parts.append({"type": "text", "text": content_text})
                    content_parts.append(
                        {
                            "type": "input_audio",
                            "input_audio": {"data": b64_wav, "format": "wav"},
                        }
                    )
                    converted.append({"role": "user", "content": content_parts})
                else:
                    converted.append({"role": "user", "content": content_text})
            elif role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.get("content") or None,
                }
                tcs = msg.get("tool_calls") or []
                if tcs:
                    entry["tool_calls"] = [
                        {
                            "id": str(tc["id"]),
                            "type": "function",
                            "function": {
                                "name": str(tc["name"]),
                                "arguments": json.dumps(tc.get("arguments") or {}),
                            },
                        }
                        for tc in tcs
                    ]
                converted.append(entry)
            elif role == "tool":
                converted.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(msg.get("tool_call_id", "")),
                        "content": str(msg.get("content") or ""),
                    }
                )
        return converted

    async def stream(  # noqa: C901, PLR0915
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        if not self.api_key and not self.endpoint:
            raise RuntimeError(
                "voice.providers.openai.api_key is required in config.yaml for OpenAILLMClient"
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._convert_messages(messages),
            "stream": True,
        }
        if self.emits_audio:
            payload["modalities"] = ["text", "audio"]
            payload["audio"] = {"voice": self.voice, "format": "pcm16"}
        elif self.accepts_audio:
            payload["modalities"] = ["text"]
        if tools:
            payload["tools"] = [dict(t) for t in tools]
            if self._force_reasoning_effort_none:
                payload["reasoning_effort"] = "none"
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            payload["max_tokens"] = int(self.max_output_tokens)

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        pending_calls: dict[int, dict[str, Any]] = {}
        emitted_calls = False

        def _flush_calls() -> list[ToolCall]:
            out: list[ToolCall] = []
            for idx in sorted(pending_calls):
                raw = pending_calls[idx]
                arg_str = "".join(raw["arg_parts"]).strip()
                args = json.loads(arg_str) if arg_str else {}
                out.append(
                    ToolCall(
                        id=raw["id"] or f"openai_call_{idx}",
                        name=raw["name"],
                        arguments=args if isinstance(args, dict) else {},
                    )
                )
            pending_calls.clear()
            return out

        session = await self._get_session()
        while True:
            async with session.post(self._url(), json=payload, headers=headers) as resp:
                if resp.status >= 400:
                    err_text = await resp.text()
                    if (
                        resp.status == 400
                        and tools
                        and "reasoning_effort" not in payload
                        and "reasoning_effort" in err_text
                        and "none" in err_text
                    ):
                        self._force_reasoning_effort_none = True
                        payload = {**payload, "reasoning_effort": "none"}
                        continue
                    raise RuntimeError(f"OpenAI LLM error ({resp.status}): {err_text}")
                pcm_remainder = b""
                async for raw_data in iter_sse_data(resp.content):
                    if not raw_data:
                        continue
                    if raw_data == "[DONE]":
                        break
                    event = json.loads(raw_data)
                    if "error" in event:
                        raise RuntimeError(f"OpenAI LLM stream error: {event['error']}")
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if content:
                        yield TextDelta(text=str(content))

                    audio_delta = delta.get("audio")
                    if isinstance(audio_delta, dict):
                        transcript = audio_delta.get("transcript")
                        if transcript:
                            yield TextDelta(text=str(transcript))
                        b64_data = audio_delta.get("data")
                        if b64_data:
                            buf = pcm_remainder + base64.b64decode(str(b64_data))
                            usable = len(buf) - (len(buf) % 2)
                            pcm_remainder = buf[usable:]
                            if usable > 0:
                                yield AudioFrame(
                                    pcm_bytes=buf[:usable],
                                    sample_rate_hz=self.output_sample_rate_hz,
                                    channels=1,
                                )

                    for tc_delta in delta.get("tool_calls") or ():
                        idx = int(tc_delta.get("index", 0))
                        entry = pending_calls.setdefault(
                            idx, {"id": "", "name": "", "arg_parts": []}
                        )
                        if tc_delta.get("id"):
                            entry["id"] = str(tc_delta["id"])
                        fn = tc_delta.get("function") or {}
                        if fn.get("name"):
                            entry["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["arg_parts"].append(str(fn["arguments"]))

                    if choice.get("finish_reason") == "tool_calls" and pending_calls:
                        emitted_calls = True
                        for tc in _flush_calls():
                            yield tc
                break

        if pending_calls and not emitted_calls:
            for tc in _flush_calls():
                yield tc
