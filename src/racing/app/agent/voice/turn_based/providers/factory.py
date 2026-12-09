"""Factory wiring AppConfig into TurnBasedBackend and concrete providers."""

from __future__ import annotations

import logging
from collections.abc import Callable

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.base import STT, TTS, LLMClient
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.agent.voice.turn_based.pipeline import VoicePipeline
from racing.app.agent.voice.turn_based.providers.http import SessionFactory
from racing.app.agent.voice.turn_based.providers.llm import (
    GeminiLLMClient,
    OllamaLLMClient,
    OpenAILLMClient,
    OpenRouterLLMClient,
)
from racing.app.agent.voice.turn_based.providers.stt import (
    FasterWhisperSTT,
    GeminiSTT,
    OpenAISTT,
)
from racing.app.agent.voice.turn_based.providers.tts import (
    GeminiTTS,
    PiperTTS,
)
from racing.app.harness import Harness
from racing.common.config import (
    AppConfig,
    Provider,
    ProviderCredentialsConfig,
    TurnBasedLLMConfig,
    TurnBasedSTTConfig,
    TurnBasedTTSConfig,
    VoiceProvidersConfig,
)

logger = logging.getLogger("racing.app.agent.voice.turn_based.factory")


def _gemini_stt(cfg: TurnBasedSTTConfig, providers: VoiceProvidersConfig, session_factory: SessionFactory | None) -> STT:
    creds = providers.gemini
    return GeminiSTT(api_key=creds.api_key, model=cfg.model, language=cfg.language, base_url=creds.base_url,
                     endpoint=cfg.endpoint, session_factory=session_factory)


def _openai_stt(cfg: TurnBasedSTTConfig, providers: VoiceProvidersConfig, session_factory: SessionFactory | None) -> STT:
    creds = providers.openai
    return OpenAISTT(api_key=creds.api_key, model=cfg.model, language=cfg.language, base_url=creds.base_url,
                     endpoint=cfg.endpoint, session_factory=session_factory)


def _faster_whisper_stt(cfg: TurnBasedSTTConfig, _providers: VoiceProvidersConfig, _sf: SessionFactory | None) -> STT:
    return FasterWhisperSTT(model=cfg.model, language=cfg.language)


_STT_BUILDERS: dict[Provider, Callable[[TurnBasedSTTConfig, VoiceProvidersConfig, SessionFactory | None], STT]] = {
    Provider.GEMINI: _gemini_stt,
    Provider.OPENAI: _openai_stt,
    Provider.FASTER_WHISPER: _faster_whisper_stt,
}


def _build_stt(
    cfg: TurnBasedSTTConfig | None,
    providers: VoiceProvidersConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> STT | None:
    return _STT_BUILDERS[cfg.provider](cfg, providers, session_factory) if cfg is not None else None


def _gemini_llm(
    llm_cfg: TurnBasedLLMConfig, creds: ProviderCredentialsConfig, session_factory: SessionFactory | None
) -> LLMClient:
    if llm_cfg.emits_audio:
        raise ValueError(
            "Gemini REST generateContent does not support Level 3 audio-out with tool calling; "
            "use voice.strategy='realtime' or Level 2 (emits_audio=false with Gemini TTS)"
        )
    return GeminiLLMClient(
        api_key=creds.api_key,
        model=llm_cfg.model,
        accepts_audio=llm_cfg.accepts_audio,
        temperature=llm_cfg.temperature,
        max_output_tokens=llm_cfg.max_output_tokens,
        base_url=creds.base_url,
        endpoint=llm_cfg.endpoint,
        session_factory=session_factory,
    )


def _openai_llm(
    llm_cfg: TurnBasedLLMConfig, creds: ProviderCredentialsConfig, session_factory: SessionFactory | None
) -> LLMClient:
    model = llm_cfg.model or ""
    if (llm_cfg.accepts_audio or llm_cfg.emits_audio) and "audio" not in model.lower():
        logger.warning(
            "voice.turn_based.llm audio mode enabled with OpenAI model '%s'; "
            "OpenAI chat audio input/output requires an audio-capable model such as 'gpt-audio-1.5'",
            llm_cfg.model,
        )
    return OpenAILLMClient(
        api_key=creds.api_key,
        model=llm_cfg.model,
        accepts_audio=llm_cfg.accepts_audio,
        emits_audio=llm_cfg.emits_audio,
        voice=llm_cfg.voice,
        temperature=llm_cfg.temperature,
        max_output_tokens=llm_cfg.max_output_tokens,
        base_url=creds.base_url,
        endpoint=llm_cfg.endpoint,
        session_factory=session_factory,
    )


def _validate_text_only_llm(llm_cfg: TurnBasedLLMConfig) -> str:
    if llm_cfg.accepts_audio or llm_cfg.emits_audio:
        raise ValueError(
            f"voice.turn_based.llm.accepts_audio/emits_audio are not supported for provider '{llm_cfg.provider}' (text only)"
        )
    if not llm_cfg.model or not llm_cfg.model.strip():
        raise ValueError(f"voice.turn_based.llm.model is required when provider is '{llm_cfg.provider}'")
    return llm_cfg.model


def _ollama_llm(
    llm_cfg: TurnBasedLLMConfig, creds: ProviderCredentialsConfig, session_factory: SessionFactory | None
) -> LLMClient:
    model = _validate_text_only_llm(llm_cfg)
    return OllamaLLMClient(
        api_key=creds.api_key,
        model=model,
        temperature=llm_cfg.temperature,
        max_output_tokens=llm_cfg.max_output_tokens,
        base_url=creds.base_url,
        endpoint=llm_cfg.endpoint,
        session_factory=session_factory,
    )


def _openrouter_llm(
    llm_cfg: TurnBasedLLMConfig, creds: ProviderCredentialsConfig, session_factory: SessionFactory | None
) -> LLMClient:
    model = _validate_text_only_llm(llm_cfg)
    return OpenRouterLLMClient(
        api_key=creds.api_key,
        model=model,
        temperature=llm_cfg.temperature,
        max_output_tokens=llm_cfg.max_output_tokens,
        base_url=creds.base_url,
        endpoint=llm_cfg.endpoint,
        session_factory=session_factory,
    )


_LLM_BUILDERS: dict[Provider, Callable[[TurnBasedLLMConfig, ProviderCredentialsConfig, SessionFactory | None], LLMClient]] = {
    Provider.GEMINI: _gemini_llm,
    Provider.OPENAI: _openai_llm,
    Provider.OLLAMA: _ollama_llm,
    Provider.OPENROUTER: _openrouter_llm,
}


def _build_llm(
    config: AppConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> LLMClient:
    llm_cfg = config.voice.turn_based.llm
    creds = config.voice.providers.get(llm_cfg.provider)
    return _LLM_BUILDERS[llm_cfg.provider](llm_cfg, creds, session_factory)


def _gemini_tts(cfg: TurnBasedTTSConfig, providers: VoiceProvidersConfig, session_factory: SessionFactory | None) -> TTS:
    creds = providers.gemini
    return GeminiTTS(api_key=creds.api_key, model=cfg.model, voice=cfg.voice, base_url=creds.base_url,
                     endpoint=cfg.endpoint, session_factory=session_factory)


def _piper_tts(cfg: TurnBasedTTSConfig, _providers: VoiceProvidersConfig, _sf: SessionFactory | None) -> TTS:
    return PiperTTS(model=cfg.model, voice=cfg.voice)


_TTS_BUILDERS: dict[Provider, Callable[[TurnBasedTTSConfig, VoiceProvidersConfig, SessionFactory | None], TTS]] = {
    Provider.GEMINI: _gemini_tts,
    Provider.PIPER: _piper_tts,
}


def _build_tts(
    cfg: TurnBasedTTSConfig | None,
    providers: VoiceProvidersConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> TTS | None:
    return _TTS_BUILDERS[cfg.provider](cfg, providers, session_factory) if cfg is not None else None


def build_turn_based_backend(
    config: AppConfig,
    *,
    harness: Harness,
    audio_io: AudioIO,
    session_factory: SessionFactory | None = None,
) -> TurnBasedBackend:
    """Instantiate TurnBasedBackend and its configured STT, LLM, and TTS providers."""
    tb_cfg = config.voice.turn_based
    providers = config.voice.providers
    if tb_cfg.llm.accepts_audio:
        if tb_cfg.stt is not None:
            logger.debug(
                "Skipping primary STT (%s) because voice.turn_based.llm.accepts_audio is true",
                tb_cfg.stt.provider,
            )
        stt = None
    else:
        stt = _build_stt(tb_cfg.stt, providers, session_factory=session_factory)
    history_stt = _build_stt(tb_cfg.history_stt, providers, session_factory=session_factory)
    llm = _build_llm(config, session_factory=session_factory)
    if tb_cfg.llm.emits_audio:
        if tb_cfg.tts is not None:
            logger.debug(
                "Skipping external TTS (%s) because voice.turn_based.llm.emits_audio is true",
                tb_cfg.tts.provider,
            )
        tts = None
    else:
        tts = _build_tts(tb_cfg.tts, providers, session_factory=session_factory)

    pipeline = VoicePipeline(
        stt=stt,
        llm=llm,
        tts=tts,
        audio_io=audio_io,
        harness=harness,
        history_stt=history_stt,
        input_sample_rate_hz=audio_io.input_format.sample_rate_hz,
        max_tool_rounds=tb_cfg.max_tool_rounds,
    )
    return TurnBasedBackend(
        pipeline=pipeline,
        harness=harness,
        audio_io=audio_io,
        config=tb_cfg,
        clock=harness.now,
    )
