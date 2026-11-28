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
    GeminiLLMClient,
    GeminiSTT,
    GeminiTTS,
    LocalWhisperSTT,
    OpenAILLMClient,
    OpenAISTT,
    OpenAITTS,
    PiperTTS,
    SentenceChunker,
    TurnBasedBackend,
    VoicePipeline,
    build_turn_based_backend,
)
from racing.app.harness import Harness
from racing.common.config import AppConfig


def build_voice_backend(
    config: AppConfig,
    *,
    harness: Harness,
    audio_io: AudioIO,
) -> VoiceBackend:
    """Instantiate the configured VoiceBackend ('realtime' or 'turn_based')."""
    strategy = config.voice.strategy.strip().lower()
    if strategy == "realtime":
        return build_realtime_backend(config, harness=harness, audio_io=audio_io)
    if strategy == "turn_based":
        return build_turn_based_backend(config, harness=harness, audio_io=audio_io)
    raise ValueError(f"Unsupported voice.strategy: '{config.voice.strategy}'")


__all__ = [
    "AiohttpWebSocketTransport",
    "FakeLLMClient",
    "FakeSTT",
    "FakeTTS",
    "FakeVoiceBackend",
    "GeminiLLMClient",
    "GeminiLiveBackend",
    "GeminiSTT",
    "GeminiTTS",
    "LLMClient",
    "LocalWhisperSTT",
    "OpenAILLMClient",
    "OpenAIRealtimeBackend",
    "OpenAISTT",
    "OpenAITTS",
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
