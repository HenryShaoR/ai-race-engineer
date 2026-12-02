"""Realtime speech-to-speech VoiceBackend implementations and factory."""

from __future__ import annotations

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.realtime.base import RealtimeBackend
from racing.app.agent.voice.realtime.gemini import GeminiLiveBackend
from racing.app.agent.voice.realtime.openai import OpenAIRealtimeBackend
from racing.app.agent.voice.realtime.transport import (
    AiohttpWebSocketTransport,
    TransportFactory,
    WebSocketTransport,
)
from racing.app.harness import Harness
from racing.common.config import AppConfig, Provider

_REALTIME_BACKENDS: dict[Provider, type[RealtimeBackend]] = {
    Provider.GEMINI: GeminiLiveBackend,
    Provider.OPENAI: OpenAIRealtimeBackend,
}


def build_realtime_backend(
    config: AppConfig,
    *,
    harness: Harness,
    audio_io: AudioIO,
    transport_factory: TransportFactory | None = None,
) -> RealtimeBackend:
    """Instantiate the configured RealtimeBackend for PTT or always-on mode."""
    provider = config.voice.realtime.provider
    return _REALTIME_BACKENDS[provider](
        config.voice.realtime,
        harness,
        audio_io,
        api_key=config.voice.providers.get(provider).api_key,
        ptt_enabled=not config.voice.push_to_talk.is_always_on,
        transport_factory=transport_factory,
    )


__all__ = [
    "AiohttpWebSocketTransport",
    "GeminiLiveBackend",
    "OpenAIRealtimeBackend",
    "RealtimeBackend",
    "TransportFactory",
    "WebSocketTransport",
    "build_realtime_backend",
]
