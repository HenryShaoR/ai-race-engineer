"""Voice backend interfaces, factory dispatch, realtime, turn-based, and offline fakes."""

from __future__ import annotations

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.base import (
    STT,
    TTS,
    LLMClient,
    StreamChunk,
    TextDelta,
    ToolCall,
    Turn,
    VoiceBackend,
)
from racing.app.agent.voice.fake import (
    FakeLLMClient,
    FakeSTT,
    FakeTTS,
    FakeVoiceBackend,
    ScriptedTurn,
    synthesize_tone_pcm,
)
from racing.app.agent.voice.realtime import (
    AiohttpWebSocketTransport,
    GeminiLiveBackend,
    OpenAIRealtimeBackend,
    RealtimeBackend,
    TransportFactory,
    WebSocketTransport,
    build_realtime_backend,
)
from racing.app.agent.voice.turn_based import (
    FasterWhisperSTT,
    GeminiLLMClient,
    GeminiSTT,
    GeminiTTS,
    OllamaLLMClient,
    OpenAILLMClient,
    OpenAISTT,
    OpenRouterLLMClient,
    PiperTTS,
    SentenceChunker,
    TurnBasedBackend,
    VoicePipeline,
    build_turn_based_backend,
)
from racing.app.harness import Harness
from racing.common.config import AppConfig, VoiceStrategy

_BACKEND_BUILDERS = {
    VoiceStrategy.REALTIME: build_realtime_backend,
    VoiceStrategy.TURN_BASED: build_turn_based_backend,
}


def build_voice_backend(
    config: AppConfig,
    *,
    harness: Harness,
    audio_io: AudioIO,
) -> VoiceBackend:
    """Instantiate the VoiceBackend of the configured voice.strategy."""
    return _BACKEND_BUILDERS[config.voice.strategy](config, harness=harness, audio_io=audio_io)


__all__ = [
    "AiohttpWebSocketTransport",
    "FakeLLMClient",
    "FakeSTT",
    "FakeTTS",
    "FakeVoiceBackend",
    "FasterWhisperSTT",
    "GeminiLLMClient",
    "GeminiLiveBackend",
    "GeminiSTT",
    "GeminiTTS",
    "LLMClient",
    "OllamaLLMClient",
    "OpenAILLMClient",
    "OpenAIRealtimeBackend",
    "OpenAISTT",
    "OpenRouterLLMClient",
    "PiperTTS",
    "RealtimeBackend",
    "STT",
    "ScriptedTurn",
    "SentenceChunker",
    "StreamChunk",
    "TTS",
    "TextDelta",
    "ToolCall",
    "TransportFactory",
    "Turn",
    "TurnBasedBackend",
    "VoiceBackend",
    "VoicePipeline",
    "WebSocketTransport",
    "build_realtime_backend",
    "build_turn_based_backend",
    "build_voice_backend",
    "synthesize_tone_pcm",
]
