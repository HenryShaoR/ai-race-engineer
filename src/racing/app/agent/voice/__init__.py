"""Voice backend interfaces and offline fake implementations."""

from racing.app.agent.voice.base import (
    LLMClient,
    STT,
    StreamChunk,
    TTS,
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

__all__ = [
    "AiohttpWebSocketTransport",
    "FakeLLMClient",
    "FakeSTT",
    "FakeTTS",
    "FakeVoiceBackend",
    "GeminiLiveBackend",
    "LLMClient",
    "OpenAIRealtimeBackend",
    "RealtimeBackend",
    "STT",
    "ScriptedTurn",
    "StreamChunk",
    "TTS",
    "TextDelta",
    "ToolCall",
    "TransportFactory",
    "Turn",
    "VoiceBackend",
    "WebSocketTransport",
    "build_realtime_backend",
    "synthesize_tone_pcm",
]
