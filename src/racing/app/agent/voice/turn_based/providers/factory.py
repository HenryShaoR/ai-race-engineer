"""Factory wiring AppConfig into TurnBasedBackend and concrete providers."""

from __future__ import annotations

import logging
import time

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.base import LLMClient, STT, TTS
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.agent.voice.turn_based.pipeline import VoicePipeline
from racing.app.agent.voice.turn_based.providers.http import SessionFactory
from racing.app.agent.voice.turn_based.providers.llm import (
    GeminiLLMClient,
    OpenAILLMClient,
)
from racing.app.agent.voice.turn_based.providers.stt import (
    GeminiSTT,
    LocalWhisperSTT,
    OpenAISTT,
)
from racing.app.agent.voice.turn_based.providers.tts import (
    GeminiTTS,
    OpenAITTS,
    PiperTTS,
)
from racing.app.harness import Harness
from racing.common.config import (
    AppConfig,
    TurnBasedSTTConfig,
    TurnBasedTTSConfig,
    VoiceProvidersConfig,
)

logger = logging.getLogger("racing.app.agent.voice.turn_based.factory")


def _build_stt(
    cfg: TurnBasedSTTConfig | None,
    providers: VoiceProvidersConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> STT | None:
    if cfg is None:
        return None
    provider = cfg.provider.strip().lower()
    if provider == "gemini":
        creds = providers.gemini
        return GeminiSTT(
            api_key=creds.api_key,
            model=cfg.model,
            language=cfg.language,
            base_url=creds.base_url,
            endpoint=cfg.endpoint,
            session_factory=session_factory,
        )
    if provider == "openai":
        creds = providers.openai
        return OpenAISTT(
            api_key=creds.api_key,
            model=cfg.model,
            language=cfg.language,
            base_url=creds.base_url,
            endpoint=cfg.endpoint,
            session_factory=session_factory,
        )
    if provider == "local_whisper":
        return LocalWhisperSTT(model=cfg.model, language=cfg.language)
    raise ValueError(f"Unsupported turn_based STT provider: '{cfg.provider}'")


def _build_llm(
    config: AppConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> LLMClient:
    llm_cfg = config.voice.turn_based.llm
    provider = llm_cfg.provider.strip().lower()
    creds = config.voice.providers.get(provider)
    if provider == "gemini":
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
    if provider == "openai":
        if (llm_cfg.accepts_audio or llm_cfg.emits_audio) and "audio" not in llm_cfg.model.lower():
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
    raise ValueError(f"Unsupported turn_based LLM provider: '{llm_cfg.provider}'")


def _build_tts(
    cfg: TurnBasedTTSConfig | None,
    providers: VoiceProvidersConfig,
    *,
    session_factory: SessionFactory | None = None,
) -> TTS | None:
    if cfg is None:
        return None
    provider = cfg.provider.strip().lower()
    if provider == "gemini":
        creds = providers.gemini
        return GeminiTTS(
            api_key=creds.api_key,
            model=cfg.model,
            voice=cfg.voice,
            base_url=creds.base_url,
            endpoint=cfg.endpoint,
            session_factory=session_factory,
        )
    if provider == "openai":
        creds = providers.openai
        return OpenAITTS(
            api_key=creds.api_key,
            model=cfg.model,
            voice=cfg.voice,
            base_url=creds.base_url,
            endpoint=cfg.endpoint,
            session_factory=session_factory,
        )
    if provider == "piper":
        return PiperTTS(model=cfg.model, voice=cfg.voice)
    raise ValueError(f"Unsupported turn_based TTS provider: '{cfg.provider}'")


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
        clock=getattr(harness, "_clock", None) or time.time,
    )
