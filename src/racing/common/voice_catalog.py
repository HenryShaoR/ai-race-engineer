"""Known voice models and voices, offered as choices by the config editor.

Realtime models are exactly what the config accepts. The turn-based lists mirror the README's
"Supported Turn-Based Models" tables; any other model name still loads (providers add models
faster than this list), so editors should allow typing one in.
"""

from __future__ import annotations

from typing import Any

from racing.common.config import (
    DEFAULT_TURN_BASED_LLM_MODELS,
    DEFAULT_TURN_BASED_STT_MODELS,
    DEFAULT_TURN_BASED_TTS_MODELS,
    DEFAULT_VOICES,
    VALID_REALTIME_MODELS_BY_PROVIDER,
    Provider,
)

PROVIDER_NAMES = {Provider.GEMINI: "Google Gemini", Provider.OPENAI: "OpenAI", Provider.OLLAMA: "Ollama (local)",
                  Provider.OPENROUTER: "OpenRouter", Provider.FASTER_WHISPER: "Faster Whisper (local)",
                  Provider.PIPER: "Piper (local)"}

VOICES: dict[Provider, list[str]] = {
    Provider.GEMINI: ["Orus", "Kore", "Puck", "Charon", "Fenrir", "Aoede", "Leda", "Zephyr", "Sadaltager"],
    Provider.OPENAI: ["cedar", "marin", "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse"],
}

STT_MODELS: dict[Provider, list[str]] = {
    Provider.GEMINI: ["gemini-3.5-transcribe", "gemini-3.5-transcribe-live"],
    Provider.OPENAI: ["gpt-transcribe", "gpt-live-transcribe"],
    Provider.FASTER_WHISPER: ["tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"],
}

# Model -> what it can do with audio: accepts = can hear the driver directly (no STT needed),
# emits = speaks itself (no TTS needed).
_GEMINI_LLMS = ["gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen","gemini-3.8-flash",
                "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-pro",
                "gemini-3-flash-preview"]
_OPENAI_TEXT_LLMS = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-6-astra", "gpt-6.1-sol",
                     "gpt-6-sol", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.5-pro", "gpt-5.4",
                     "gpt-5.4-pro", "gpt-5.4-mini", "gpt-5.2", "gpt-5.2-pro"]
LLM_MODELS: dict[Provider, list[dict[str, Any]]] = {
    Provider.GEMINI: [{"model": m, "accepts_audio": True, "emits_audio": False} for m in _GEMINI_LLMS],
    Provider.OPENAI: [{"model": m, "accepts_audio": False, "emits_audio": False} for m in _OPENAI_TEXT_LLMS]
    + [{"model": "gpt-audio-1.5", "accepts_audio": True, "emits_audio": True}],
    Provider.OLLAMA: [],  # user enters any local model installed in Ollama
    Provider.OPENROUTER: [],  # user enters any OpenRouter model slug
}

# Where each provider lists its voices (the lists change too often to copy here).
VOICE_DOCS = {
    Provider.GEMINI: "https://aistudio.google.com/docs/speech-generation#prebuilt-voices",
    Provider.OPENAI: "https://platform.openai.com/docs/guides/text-to-speech#voice-options",
}

TTS_MODELS: dict[Provider, list[str]] = {
    Provider.GEMINI: ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"],
    Provider.PIPER: [],  # the model is a path to a local .onnx voice
}


def voice_catalog() -> dict[str, Any]:
    return {
        "provider_names": PROVIDER_NAMES,
        "voices": VOICES,
        "voice_docs": VOICE_DOCS,
        "realtime_models": {p: sorted(models) for p, models in VALID_REALTIME_MODELS_BY_PROVIDER.items()},
        "stt_models": STT_MODELS,
        "llm_models": LLM_MODELS,
        "tts_models": TTS_MODELS,
        "defaults": {
            "stt": DEFAULT_TURN_BASED_STT_MODELS,
            "llm": DEFAULT_TURN_BASED_LLM_MODELS,
            "tts": DEFAULT_TURN_BASED_TTS_MODELS,
            "voice": DEFAULT_VOICES,
        },
    }
