"""Concrete Level 1, 2 & 3 streaming LLMClient providers (Gemini, OpenAI, Ollama, and OpenRouter via aiohttp)."""

from __future__ import annotations

import base64
import itertools
import json
import logging
import re
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import Any

from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import LLMClient, StreamChunk, TextDelta, ToolCall
from racing.app.agent.voice.turn_based.providers.http import (
    GEMINI,
    OLLAMA,
    OPENAI,
    OPENROUTER,
    BaseAiohttpClient,
    Pcm16Aligner,
    ProviderHttpError,
    SessionFactory,
    iter_sse_data,
    pcm16_to_wav_bytes,
)
from racing.app.harness import ToolSchema
from racing.common.gemini_schema import sanitize_gemini_function_declarations

logger = logging.getLogger("racing.app.agent.voice.turn_based.llm")

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_GPT_VERSION_RE = re.compile(r"^gpt-(\d+)(?:\.(\d+))?")


def _needs_reasoning_effort_none(model: str) -> bool:
    """Return True for OpenAI GPT-5.6+ models that require reasoning_effort='none' with tools."""
    match = _GPT_VERSION_RE.match(model.strip().lower())
    if not match:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor) >= (5, 6)


def _wav_b64(msg: Mapping[str, Any]) -> str | None:
    """The message's ``audio_in`` PCM as a base64 WAV, or None when it carries no audio."""
    audio_in = msg.get("audio_in")
    if not isinstance(audio_in, (bytes, bytearray)) or not audio_in:
        return None
    sample_rate_hz = int(msg.get("sample_rate_hz") or 16000)
    wav_bytes = pcm16_to_wav_bytes(bytes(audio_in), sample_rate_hz=sample_rate_hz)
    return base64.b64encode(wav_bytes).decode("ascii")


class _SseLLMClient(BaseAiohttpClient, LLMClient):
    """An LLM that streams its answer as server-sent JSON events."""

    def _url(self) -> str:
        raise NotImplementedError

    async def _sse_events(self, payload: Mapping[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """POST ``payload`` and yield each decoded event until ``[DONE]`` or the stream ends."""
        session = await self._get_session()
        async with session.post(self._url(), json=payload, headers=self._json_headers()) as resp:
            await self._raise_for_status(resp, "LLM")
            async for raw_data in iter_sse_data(resp.content):
                if not raw_data:
                    continue
                if raw_data == "[DONE]":
                    break
                event = json.loads(raw_data)
                if "error" in event:
                    raise RuntimeError(f"{self.vendor.label} LLM stream error: {event['error']}")
                yield event


# --------------------------------------------------------------------------- Gemini


def _gemini_user_parts(msg: Mapping[str, Any], content: str) -> list[dict[str, Any]]:
    b64_wav = _wav_b64(msg)
    if b64_wav is None:
        return [{"text": content}]
    parts: list[dict[str, Any]] = [{"text": content}] if content.strip() else []
    parts.append({"inlineData": {"mimeType": "audio/wav", "data": b64_wav}})
    return parts


def _gemini_model_parts(msg: Mapping[str, Any], content: str) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"text": content}] if content else []
    for tc in msg.get("tool_calls") or ():
        part: dict[str, Any] = {"functionCall": {"name": str(tc["name"]), "args": dict(tc.get("arguments") or {})}}
        if tc.get("thought_signature"):
            part["thoughtSignature"] = str(tc["thought_signature"])
        parts.append(part)
    return parts


def _gemini_function_response(msg: Mapping[str, Any]) -> dict[str, Any]:
    raw_resp = msg.get("content", "")
    try:
        parsed = json.loads(raw_resp) if isinstance(raw_resp, str) else raw_resp
    except json.JSONDecodeError:
        parsed = {"result": str(raw_resp)}
    if not isinstance(parsed, dict):
        parsed = {"result": parsed}
    return {"functionResponse": {"name": str(msg.get("name", "")), "response": {"output": parsed}}}


def _append_function_response(contents: list[dict[str, Any]], part: dict[str, Any]) -> None:
    """Consecutive tool results go back to Gemini as one user turn."""
    last = contents[-1] if contents else None
    if last is not None and last["role"] == "user" and all("functionResponse" in p for p in last["parts"]):
        last["parts"].append(part)
    else:
        contents.append({"role": "user", "parts": [part]})


def _gemini_part_chunks(part: Any, call_ids: Iterator[int]) -> Iterator[StreamChunk]:
    """The text and tool call in one streamed part (thought parts are skipped)."""
    if not isinstance(part, dict) or part.get("thought"):
        return
    text = part.get("text")
    if text:
        yield TextDelta(text=str(text))
    fc = part.get("functionCall")
    if isinstance(fc, dict) and fc.get("name"):
        seq = next(call_ids)
        raw_args = fc.get("args") or {}
        thought_sig = part.get("thoughtSignature")
        yield ToolCall(
            id=str(fc.get("id") or f"gemini_call_{seq}"),
            name=str(fc["name"]),
            arguments=raw_args if isinstance(raw_args, dict) else {},
            thought_signature=str(thought_sig) if thought_sig else None,
        )


class GeminiLLMClient(_SseLLMClient):
    """Streaming Gemini REST generateContent LLMClient (Level 1 text & Level 2 audio-in + tools)."""

    vendor = GEMINI
    provider_schema: str = ToolSchema.GEMINI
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
    def _convert_messages(
        messages: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Chat messages as Gemini's (systemInstruction, contents)."""
        system_texts: list[str] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role", "user")).lower()
            content = str(msg.get("content") or "")
            if role == "system":
                if content.strip():
                    system_texts.append(content.strip())
            elif role == "user":
                contents.append({"role": "user", "parts": _gemini_user_parts(msg, content)})
            elif role == "assistant":
                parts = _gemini_model_parts(msg, content)
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                _append_function_response(contents, _gemini_function_response(msg))
        sys_inst = {"parts": [{"text": "\n\n".join(system_texts)}]} if system_texts else None
        return sys_inst, contents

    def _build_payload(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        system_instruction, contents = self._convert_messages(messages)
        payload: dict[str, Any] = {"contents": contents}
        if system_instruction is not None:
            payload["systemInstruction"] = system_instruction
        if tools:
            payload["tools"] = [
                {"functionDeclarations": sanitize_gemini_function_declarations([dict(t) for t in tools])}
            ]
        gen_cfg: dict[str, Any] = {}
        if self.temperature is not None:
            gen_cfg["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            gen_cfg["maxOutputTokens"] = int(self.max_output_tokens)
        if gen_cfg:
            payload["generationConfig"] = gen_cfg
        return payload

    async def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        self._require_credentials()
        call_ids = itertools.count(1)
        async for event in self._sse_events(self._build_payload(messages, tools)):
            for cand in event.get("candidates") or ():
                for part in (cand.get("content") or {}).get("parts") or ():
                    for chunk in _gemini_part_chunks(part, call_ids):
                        yield chunk


# --------------------------------------------------------------------------- OpenAI


def _openai_user_message(msg: Mapping[str, Any]) -> dict[str, Any]:
    content_text = str(msg.get("content") or "")
    b64_wav = _wav_b64(msg)
    if b64_wav is None:
        return {"role": "user", "content": content_text}
    parts: list[dict[str, Any]] = [{"type": "text", "text": content_text}] if content_text.strip() else []
    parts.append({"type": "input_audio", "input_audio": {"data": b64_wav, "format": "wav"}})
    return {"role": "user", "content": parts}


def _openai_assistant_message(msg: Mapping[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or None}
    tcs = msg.get("tool_calls") or []
    if tcs:
        entry["tool_calls"] = [
            {
                "id": str(tc["id"]),
                "type": "function",
                "function": {"name": str(tc["name"]), "arguments": json.dumps(tc.get("arguments") or {})},
            }
            for tc in tcs
        ]
    return entry


class _OpenAIToolCallAccumulator:
    """Tool calls arrive as fragments keyed by index; this joins them into whole ToolCalls."""

    def __init__(self) -> None:
        self._pending: dict[int, dict[str, Any]] = {}
        self.emitted = False

    def __bool__(self) -> bool:
        return bool(self._pending)

    def add_delta(self, tc_delta: Mapping[str, Any]) -> None:
        idx = int(tc_delta.get("index", 0))
        entry = self._pending.setdefault(idx, {"id": "", "name": "", "arg_parts": []})
        if tc_delta.get("id"):
            entry["id"] = str(tc_delta["id"])
        fn = tc_delta.get("function") or {}
        if fn.get("name"):
            entry["name"] += str(fn["name"])
        if fn.get("arguments"):
            entry["arg_parts"].append(str(fn["arguments"]))

    def flush(self) -> list[ToolCall]:
        out: list[ToolCall] = []
        for idx in sorted(self._pending):
            raw = self._pending[idx]
            arg_str = "".join(raw["arg_parts"]).strip()
            args = json.loads(arg_str) if arg_str else {}
            out.append(
                ToolCall(
                    id=raw["id"] or f"openai_call_{idx}",
                    name=raw["name"],
                    arguments=args if isinstance(args, dict) else {},
                )
            )
        self._pending.clear()
        self.emitted = True
        return out


class OpenAILLMClient(_SseLLMClient):
    """Streaming OpenAI Chat Completions LLMClient (Level 1 text, Level 2 audio-in, Level 3 audio-out)."""

    vendor = OPENAI
    provider_schema: str = ToolSchema.OPENAI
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
                converted.append(_openai_user_message(msg))
            elif role == "assistant":
                converted.append(_openai_assistant_message(msg))
            elif role == "tool":
                converted.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(msg.get("tool_call_id", "")),
                        "content": str(msg.get("content") or ""),
                    }
                )
        return converted

    def _build_payload(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": self._convert_messages(messages), "stream": True}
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
        return payload

    @staticmethod
    def _asks_for_reasoning_effort_none(err: ProviderHttpError, payload: Mapping[str, Any], has_tools: bool) -> bool:
        """Newer models reject tools unless reasoning_effort is 'none' (and say so in a 400)."""
        return (
            err.status == 400
            and has_tools
            and "reasoning_effort" not in payload
            and "reasoning_effort" in err.body
            and "none" in err.body
        )

    async def _events(self, payload: dict[str, Any], has_tools: bool) -> AsyncIterator[dict[str, Any]]:
        """The response events, retrying once with reasoning_effort='none' when the model asks for it."""
        try:
            async for event in self._sse_events(payload):
                yield event
            return
        except ProviderHttpError as err:
            if not self._asks_for_reasoning_effort_none(err, payload, has_tools):
                raise
        self._force_reasoning_effort_none = True
        async for event in self._sse_events({**payload, "reasoning_effort": "none"}):
            yield event

    def _delta_chunks(self, delta: Mapping[str, Any], aligner: Pcm16Aligner) -> Iterator[StreamChunk]:
        """Text, spoken transcript and whole-sample audio in one streamed delta."""
        content = delta.get("content")
        if content:
            yield TextDelta(text=str(content))
        audio_delta = delta.get("audio")
        if not isinstance(audio_delta, dict):
            return
        transcript = audio_delta.get("transcript")
        if transcript:
            yield TextDelta(text=str(transcript))
        b64_data = audio_delta.get("data")
        if b64_data:
            pcm = aligner.feed(base64.b64decode(str(b64_data)))
            if pcm:
                yield AudioFrame(pcm_bytes=pcm, sample_rate_hz=self.output_sample_rate_hz, channels=1)

    async def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        self._require_credentials()
        calls = _OpenAIToolCallAccumulator()
        aligner = Pcm16Aligner()
        async for event in self._events(self._build_payload(messages, tools), bool(tools)):
            choices = event.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}
            for chunk in self._delta_chunks(delta, aligner):
                yield chunk
            for tc_delta in delta.get("tool_calls") or ():
                calls.add_delta(tc_delta)
            if choice.get("finish_reason") == "tool_calls" and calls:
                for tc in calls.flush():
                    yield tc
        if calls and not calls.emitted:
            for tc in calls.flush():
                yield tc


# --------------------------------------------------------------------------- OpenAI-compatible (Ollama, OpenRouter)


class OpenRouterLLMClient(OpenAILLMClient):
    """Streaming OpenRouter Chat Completions LLMClient (Level 1 text + tools)."""

    vendor = OPENROUTER

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(
            api_key=api_key,
            model=model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            base_url=base_url or DEFAULT_OPENROUTER_BASE_URL,
            endpoint=endpoint,
            session_factory=session_factory,
            timeout_s=timeout_s,
        )


class OllamaLLMClient(OpenAILLMClient):
    """Streaming local Ollama LLMClient via its OpenAI-compatible /v1 API (Level 1 text + tools)."""

    vendor = OLLAMA

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(
            api_key=api_key,
            model=model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            base_url=base_url or DEFAULT_OLLAMA_BASE_URL,
            endpoint=endpoint,
            session_factory=session_factory,
            timeout_s=timeout_s,
        )

    def _require_credentials(self) -> None:
        return  # local server; no key needed

    def _build_payload(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        payload = super()._build_payload(messages, tools)
        payload["reasoning_effort"] = "none"
        return payload
