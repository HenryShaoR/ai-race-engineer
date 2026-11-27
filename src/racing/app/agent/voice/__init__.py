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

__all__ = [
    "FakeLLMClient",
    "FakeSTT",
    "FakeTTS",
    "FakeVoiceBackend",
    "LLMClient",
    "STT",
    "ScriptedTurn",
    "StreamChunk",
    "TTS",
    "TextDelta",
    "ToolCall",
    "Turn",
    "VoiceBackend",
    "synthesize_tone_pcm",
]
