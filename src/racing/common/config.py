"""Configuration loading for sampler and app processes."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


CONFIG_PATH = Path("config.yaml")
DEFAULT_REALTIME_MODEL = "gemini-3.8-live"
DEFAULT_GEMINI_VOICE = "Orus"
DEFAULT_OPENAI_VOICE = "cedar"
VALID_REALTIME_MODELS_BY_PROVIDER: dict[str, frozenset[str]] = {
    "gemini": frozenset(
        {
            "gemini-3.8-live",
            "gemini-2.5-flash-native-audio-preview-12-2025",
            "gemini-3.1-flash-live-preview",
        }
    ),
    "openai": frozenset(
        {
            "gpt-realtime-2.1-mini",
            "gpt-realtime-2.1",
            "gpt-realtime",
            "gpt-realtime-mini",
        }
    ),
}
REALTIME_MODEL_TO_PROVIDER: dict[str, str] = {
    model: provider
    for provider, models in VALID_REALTIME_MODELS_BY_PROVIDER.items()
    for model in models
}
_VALID_PTT_SOURCES = frozenset({"keyboard", "wheel", "both", "none"})
_VALID_VOICE_STRATEGIES = frozenset({"realtime", "turn_based"})
_VALID_STT_PROVIDERS = frozenset({"gemini", "openai", "local_whisper"})
_VALID_LLM_PROVIDERS = frozenset({"gemini", "openai"})
_VALID_TTS_PROVIDERS = frozenset({"gemini", "openai", "piper"})
DEFAULT_TURN_BASED_LLM_MODEL = "gemini-3.8-flash"
DEFAULT_TURN_BASED_OPENAI_LLM_MODEL = "gpt-6-luna"
DEFAULT_TURN_BASED_STT_MODELS = {
    "gemini": "gemini-3.5-transcribe",
    "openai": "gpt-transcribe",
}
DEFAULT_TURN_BASED_TTS_MODELS = {
    "gemini": "gemini-3.8-flash-lite-tts",
    "openai": "gpt-4o-mini-tts",
}


def derive_realtime_provider(model: str) -> str:
    """Derive the realtime backend provider from a supported model identifier."""
    cleaned = str(model).strip()
    provider = REALTIME_MODEL_TO_PROVIDER.get(cleaned)
    if provider is None:
        raise ValueError(
            f"Invalid voice.realtime.model '{cleaned}'; "
            f"expected one of {sorted(REALTIME_MODEL_TO_PROVIDER)}"
        )
    return provider


@dataclass
class DatabaseConfig:
    """SQLite database configuration."""

    path: Path = Path("data/race_engineer.db")
    busy_timeout_ms: int = 5000


@dataclass
class AccBroadcastConfig:
    """ACC broadcasting API (UDP) client settings. ``None`` port/password = read broadcasting.json."""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int | None = None
    password: str | None = None
    command_password: str | None = None
    update_ms: int = 250


@dataclass
class AcAppConfig:
    """AC only: read the AiRaceEngineer in-game app's shared-memory block (other cars)."""

    enabled: bool = True


@dataclass
class LmuConfig:
    """Le Mans Ultimate: which shared-memory export to read."""

    # builtin = LMU's own LMU_Data export (Settings > Gameplay > Enable Plugins);
    # rf2_plugin = TheIronWolf's rF2 plugin installed in LMU (fallback, not yet verified live).
    source: str = "builtin"


@dataclass
class SamplerConfig:
    """Sampler loop and transport configuration."""

    game_id: str = "f1"
    tick_hz: float = 20.0
    udp_host: str = "127.0.0.1"
    udp_port: int = 20777
    shm_stall_s: float = 2.0
    acc_broadcast: AccBroadcastConfig = field(default_factory=AccBroadcastConfig)
    ac_app: AcAppConfig = field(default_factory=AcAppConfig)
    lmu: LmuConfig = field(default_factory=LmuConfig)


@dataclass
class PushToTalkConfig:
    """Push-to-talk hotkey, wheel button, and clip-window configuration."""

    source: str = "both"
    key_binding: str = "F9"
    wheel_device: str | None = None
    wheel_button: int | None = None
    min_clip_ms: int = 300
    max_clip_ms: int = 15000
    pre_roll_ms: int = 150
    tail_pad_ms: int = 150
    silence_gate_enabled: bool = True
    min_rms_dbfs: float = -45.0
    min_snr_db: float = 4.5
    max_gate_dbfs: float = -26.0
    min_speech_ms: int = 40

    @property
    def is_always_on(self) -> bool:
        """Return True when PTT gating is disabled (always-on mic for realtime strategy)."""
        return self.source == "none"


@dataclass
class AudioConfig:
    """Audio input/output device and PCM format configuration."""

    input_device: str = "default"
    output_device: str = "default"
    sample_rate_hz: int = 16000
    channels: int = 1
    duck_game_audio: bool = False
    callouts_dir: Path = Path("assets/callouts")


@dataclass
class ProviderCredentialsConfig:
    """Shared API credentials and optional base URL override for a voice model provider."""

    api_key: str | None = None
    base_url: str | None = None


@dataclass
class VoiceProvidersConfig:
    """Shared provider credentials used across realtime and turn-based backends."""

    gemini: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)
    openai: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)

    def get(self, provider: str) -> ProviderCredentialsConfig:
        """Return credentials config for 'gemini' or 'openai'."""
        cleaned = provider.strip().lower()
        if cleaned == "gemini":
            return self.gemini
        if cleaned == "openai":
            return self.openai
        raise ValueError(f"Unsupported voice provider: '{provider}'")


@dataclass
class RealtimeConfig:
    """Realtime voice model transport configuration."""

    model: str = DEFAULT_REALTIME_MODEL
    voice: str | None = None
    session_max_age_s: float = 540.0
    endpoint: str | None = None

    @property
    def provider(self) -> str:
        """Derive active provider ('gemini' or 'openai') from model name."""
        return derive_realtime_provider(self.model)


@dataclass
class TurnBasedSTTConfig:
    """Speech-to-text stage configuration for TurnBasedBackend."""

    provider: str = "gemini"
    model: str | None = None
    language: str | None = None
    endpoint: str | None = None

    def __post_init__(self) -> None:
        # An unset model resolves to the provider's default so the config
        # always names the model that will actually be used.
        if self.model is None:
            self.model = DEFAULT_TURN_BASED_STT_MODELS.get(self.provider)


@dataclass
class TurnBasedLLMConfig:
    """Streaming LLM stage configuration for TurnBasedBackend."""

    provider: str = "gemini"
    model: str = DEFAULT_TURN_BASED_LLM_MODEL
    accepts_audio: bool = False
    emits_audio: bool = False
    voice: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    endpoint: str | None = None


@dataclass
class TurnBasedTTSConfig:
    """Text-to-speech stage configuration for TurnBasedBackend."""

    provider: str = "gemini"
    model: str | None = None
    voice: str | None = None
    endpoint: str | None = None

    def __post_init__(self) -> None:
        if self.model is None:
            self.model = DEFAULT_TURN_BASED_TTS_MODELS.get(self.provider)


@dataclass
class TurnBasedConfig:
    """Turn-based pipeline, context window, and compaction configuration."""

    stt: TurnBasedSTTConfig | None = field(default_factory=TurnBasedSTTConfig)
    history_stt: TurnBasedSTTConfig | None = None
    llm: TurnBasedLLMConfig = field(default_factory=TurnBasedLLMConfig)
    tts: TurnBasedTTSConfig | None = field(default_factory=TurnBasedTTSConfig)
    max_history_turns: int = 12
    max_history_chars: int = 12000
    keep_recent_turns: int = 6
    pending_context_max_items: int = 16
    pending_context_ttl_s: float = 120.0
    max_tool_rounds: int = 6


@dataclass
class VoiceConfig:
    """Top-level voice agent configuration."""

    strategy: str = "realtime"
    providers: VoiceProvidersConfig = field(default_factory=VoiceProvidersConfig)
    push_to_talk: PushToTalkConfig = field(default_factory=PushToTalkConfig)
    realtime: RealtimeConfig = field(
        default_factory=lambda: RealtimeConfig(voice=DEFAULT_GEMINI_VOICE)
    )
    turn_based: TurnBasedConfig = field(default_factory=TurnBasedConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)


@dataclass
class AppConfig:
    """Top-level configuration shared by sampler and app."""

    db: DatabaseConfig = field(default_factory=DatabaseConfig)
    sampler: SamplerConfig = field(default_factory=SamplerConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    log_level: str = "INFO"


def _parse_config_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix not in {".yaml", ".yml"}:
        raise ValueError(
            f"Unsupported config format '{path.suffix}'; only YAML (.yaml/.yml) is supported"
        )
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to load YAML configuration files") from exc
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, bool):
        raise ValueError("Expected integer or null, got bool")
    return int(value)


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, bool):
        raise ValueError("Expected float or null, got bool")
    return float(value)


def _auto_or(value: Any, convert: Any) -> Any:
    """``None`` or ``"auto"`` means read from the game's own settings file."""
    if value is None or (isinstance(value, str) and value.strip().lower() == "auto"):
        return None
    return convert(value)


def _parse_acc_broadcast(raw: Any) -> AccBroadcastConfig:
    if raw is None:
        return AccBroadcastConfig()
    if not isinstance(raw, dict):
        raise ValueError("sampler.acc_broadcast must be a mapping")
    update_ms = int(raw.get("update_ms", 250))
    if update_ms <= 0:
        raise ValueError("sampler.acc_broadcast.update_ms must be > 0")
    port = _auto_or(raw.get("port"), int)
    if port is not None and not 0 < port < 65536:
        raise ValueError("sampler.acc_broadcast.port must be 1-65535 or auto")
    return AccBroadcastConfig(
        enabled=bool(raw.get("enabled", True)),
        host=str(raw.get("host", "127.0.0.1")),
        port=port,
        password=_auto_or(raw.get("password"), str),
        command_password=_auto_or(raw.get("command_password"), str),
        update_ms=update_ms,
    )


def _parse_stt_config(raw: Any, *, field_name: str) -> TurnBasedSTTConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} must be a mapping or null")
    provider = str(raw.get("provider", "gemini")).strip().lower()
    if provider not in _VALID_STT_PROVIDERS:
        raise ValueError(
            f"Invalid {field_name}.provider '{provider}'; expected one of {sorted(_VALID_STT_PROVIDERS)}"
        )
    return TurnBasedSTTConfig(
        provider=provider,
        model=_optional_str(raw.get("model")),
        language=_optional_str(raw.get("language")),
        endpoint=_optional_str(raw.get("endpoint")),
    )


def load_app_config() -> AppConfig:
    """Load configuration from the hardcoded centralised config.yaml (or defaults if absent)."""
    return load_config(CONFIG_PATH) if CONFIG_PATH.exists() else load_config()


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load configuration from an optional YAML file."""
    data: dict[str, Any] = {}
    if path is not None:
        cfg_path = Path(path)
        if not cfg_path.exists():
            raise FileNotFoundError(cfg_path)
        data = _parse_config_file(cfg_path)

    db_data = data.get("db", {})
    sampler_data = data.get("sampler", {})
    voice_data = data.get("voice", {}) if isinstance(data.get("voice"), dict) else {}
    ptt_data = (
        voice_data.get("push_to_talk", {})
        if isinstance(voice_data.get("push_to_talk"), dict)
        else {}
    )
    audio_data = (
        voice_data.get("audio", {})
        if isinstance(voice_data.get("audio"), dict)
        else {}
    )
    realtime_data = (
        voice_data.get("realtime", {})
        if isinstance(voice_data.get("realtime"), dict)
        else {}
    )
    providers_data = (
        voice_data.get("providers", {})
        if isinstance(voice_data.get("providers"), dict)
        else {}
    )
    turn_based_data = (
        voice_data.get("turn_based", {})
        if isinstance(voice_data.get("turn_based"), dict)
        else {}
    )

    db_path = Path(db_data.get("path", "data/race_engineer.db"))
    busy_timeout = int(db_data.get("busy_timeout_ms", 5000))
    game_id = str(sampler_data.get("game_id", "f1"))
    tick_hz = float(sampler_data.get("tick_hz", 20.0))
    udp_host = str(sampler_data.get("udp_host", "127.0.0.1"))
    udp_port = int(sampler_data.get("udp_port", 20777))
    shm_data = sampler_data.get("shm", {}) if isinstance(sampler_data.get("shm"), dict) else {}
    shm_stall_s = float(shm_data.get("stall_s", 2.0))
    acc_broadcast = _parse_acc_broadcast(sampler_data.get("acc_broadcast"))
    ac_app_data = sampler_data.get("ac_app")
    if ac_app_data is not None and not isinstance(ac_app_data, dict):
        raise ValueError("sampler.ac_app must be a mapping")
    ac_app = AcAppConfig(enabled=bool((ac_app_data or {}).get("enabled", True)))
    lmu_data = sampler_data.get("lmu")
    if lmu_data is not None and not isinstance(lmu_data, dict):
        raise ValueError("sampler.lmu must be a mapping")
    lmu_source = str((lmu_data or {}).get("source", "builtin")).strip().lower()
    if lmu_source not in ("builtin", "rf2_plugin"):
        raise ValueError("sampler.lmu.source must be builtin or rf2_plugin")
    lmu = LmuConfig(source=lmu_source)
    log_level = str(data.get("log_level", "INFO")).upper()

    voice_strategy = str(voice_data.get("strategy", "realtime")).strip().lower()
    if voice_strategy not in _VALID_VOICE_STRATEGIES:
        raise ValueError(
            f"Invalid voice.strategy '{voice_strategy}'; expected one of {sorted(_VALID_VOICE_STRATEGIES)}"
        )

    raw_ptt_source = ptt_data.get("source", "both")
    ptt_source = "none" if raw_ptt_source is None else str(raw_ptt_source).strip().lower()
    if ptt_source not in _VALID_PTT_SOURCES:
        raise ValueError(
            f"Invalid push_to_talk.source '{ptt_source}'; expected one of {sorted(_VALID_PTT_SOURCES)}"
        )
    if ptt_source == "none" and voice_strategy != "realtime":
        raise ValueError(
            "voice.push_to_talk.source='none' (always-on) is only supported when voice.strategy is 'realtime'"
        )
    key_binding = str(ptt_data.get("key_binding", "F9"))
    wheel_device = _optional_str(ptt_data.get("wheel_device"))
    wheel_button = _optional_int(ptt_data.get("wheel_button"))
    min_clip_ms = int(ptt_data.get("min_clip_ms", 300))
    max_clip_ms = int(ptt_data.get("max_clip_ms", 15000))
    pre_roll_ms = int(ptt_data.get("pre_roll_ms", 150))
    tail_pad_ms = int(ptt_data.get("tail_pad_ms", 150))
    silence_gate_enabled = bool(ptt_data.get("silence_gate_enabled", True))
    min_rms_dbfs = float(ptt_data.get("min_rms_dbfs", -45.0))
    min_snr_db = float(ptt_data.get("min_snr_db", 4.5))
    max_gate_dbfs = float(ptt_data.get("max_gate_dbfs", -26.0))
    min_speech_ms = int(ptt_data.get("min_speech_ms", 40))
    if min_clip_ms < 0 or pre_roll_ms < 0 or tail_pad_ms < 0 or min_speech_ms < 0:
        raise ValueError("Push-to-talk durations (min_clip_ms, pre_roll_ms, tail_pad_ms, min_speech_ms) must be >= 0")
    if max_clip_ms < min_clip_ms:
        raise ValueError("push_to_talk.max_clip_ms must be >= min_clip_ms")
    if min_snr_db < 0.0:
        raise ValueError("push_to_talk.min_snr_db must be >= 0.0")
    if not (min_rms_dbfs <= max_gate_dbfs <= 0.0):
        raise ValueError("push_to_talk must satisfy min_rms_dbfs <= max_gate_dbfs <= 0.0")

    sample_rate_hz = int(audio_data.get("sample_rate_hz", 16000))
    channels = int(audio_data.get("channels", 1))
    if sample_rate_hz <= 0:
        raise ValueError("voice.audio.sample_rate_hz must be positive")
    if channels not in (1, 2):
        raise ValueError("voice.audio.channels must be 1 or 2")

    if "provider" in realtime_data:
        raise ValueError(
            "voice.realtime.provider is not used; provider is derived automatically from voice.realtime.model"
        )
    if "gemini" in realtime_data or "openai" in realtime_data:
        raise ValueError(
            "voice.realtime.gemini and voice.realtime.openai are no longer supported; "
            "move API keys to voice.providers.{gemini,openai}.api_key and voice to voice.realtime.voice"
        )
    raw_rt_model = realtime_data.get("model")
    rt_model = (
        DEFAULT_REALTIME_MODEL
        if raw_rt_model is None
        else str(raw_rt_model).strip()
    )
    rt_provider = derive_realtime_provider(rt_model)
    if "voice" in realtime_data:
        rt_voice = _optional_str(realtime_data.get("voice"))
    else:
        rt_voice = DEFAULT_GEMINI_VOICE if rt_provider == "gemini" else DEFAULT_OPENAI_VOICE
    rt_session_max_age_s = float(realtime_data.get("session_max_age_s", 540.0))
    if rt_session_max_age_s <= 0:
        raise ValueError("voice.realtime.session_max_age_s must be positive")
    rt_endpoint = _optional_str(realtime_data.get("endpoint"))

    gem_prov_data = (
        providers_data.get("gemini", {})
        if isinstance(providers_data.get("gemini"), dict)
        else {}
    )
    oai_prov_data = (
        providers_data.get("openai", {})
        if isinstance(providers_data.get("openai"), dict)
        else {}
    )
    providers_cfg = VoiceProvidersConfig(
        gemini=ProviderCredentialsConfig(
            api_key=_optional_str(gem_prov_data.get("api_key")),
            base_url=_optional_str(gem_prov_data.get("base_url")),
        ),
        openai=ProviderCredentialsConfig(
            api_key=_optional_str(oai_prov_data.get("api_key")),
            base_url=_optional_str(oai_prov_data.get("base_url")),
        ),
    )

    if "stt" in turn_based_data:
        raw_stt = turn_based_data.get("stt")
        tb_stt = None if raw_stt is None else _parse_stt_config(raw_stt, field_name="voice.turn_based.stt")
    else:
        tb_stt = TurnBasedSTTConfig()

    raw_hist_stt = turn_based_data.get("history_stt")
    tb_history_stt = (
        None
        if raw_hist_stt is None
        else _parse_stt_config(raw_hist_stt, field_name="voice.turn_based.history_stt")
    )

    llm_data = (
        turn_based_data.get("llm", {})
        if isinstance(turn_based_data.get("llm"), dict)
        else {}
    )
    tb_llm_provider = str(llm_data.get("provider", "gemini")).strip().lower()
    if tb_llm_provider not in _VALID_LLM_PROVIDERS:
        raise ValueError(
            f"Invalid voice.turn_based.llm.provider '{tb_llm_provider}'; "
            f"expected one of {sorted(_VALID_LLM_PROVIDERS)}"
        )
    raw_tb_model = llm_data.get("model")
    default_tb_model = (
        DEFAULT_TURN_BASED_OPENAI_LLM_MODEL
        if tb_llm_provider == "openai"
        else DEFAULT_TURN_BASED_LLM_MODEL
    )
    tb_llm_model = (
        default_tb_model
        if raw_tb_model is None
        else str(raw_tb_model).strip()
    )
    if not tb_llm_model:
        raise ValueError("voice.turn_based.llm.model must not be empty")
    tb_llm = TurnBasedLLMConfig(
        provider=tb_llm_provider,
        model=tb_llm_model,
        accepts_audio=bool(llm_data.get("accepts_audio", False)),
        emits_audio=bool(llm_data.get("emits_audio", False)),
        voice=_optional_str(llm_data.get("voice")),
        temperature=_optional_float(llm_data.get("temperature")),
        max_output_tokens=_optional_int(llm_data.get("max_output_tokens")),
        endpoint=_optional_str(llm_data.get("endpoint")),
    )
    if tb_llm.max_output_tokens is not None and tb_llm.max_output_tokens <= 0:
        raise ValueError("voice.turn_based.llm.max_output_tokens must be positive")

    if "tts" in turn_based_data:
        raw_tts = turn_based_data.get("tts")
        if raw_tts is None:
            tb_tts = None
        else:
            if not isinstance(raw_tts, dict):
                raise ValueError("voice.turn_based.tts must be a mapping or null")
            tts_provider = str(raw_tts.get("provider", "gemini")).strip().lower()
            if tts_provider not in _VALID_TTS_PROVIDERS:
                raise ValueError(
                    f"Invalid voice.turn_based.tts.provider '{tts_provider}'; "
                    f"expected one of {sorted(_VALID_TTS_PROVIDERS)}"
                )
            tb_tts = TurnBasedTTSConfig(
                provider=tts_provider,
                model=_optional_str(raw_tts.get("model")),
                voice=_optional_str(raw_tts.get("voice")),
                endpoint=_optional_str(raw_tts.get("endpoint")),
            )
    else:
        tb_tts = TurnBasedTTSConfig()

    if not tb_llm.accepts_audio and tb_stt is None:
        raise ValueError(
            "voice.turn_based.stt is required when voice.turn_based.llm.accepts_audio is false"
        )
    if not tb_llm.emits_audio and tb_tts is None:
        raise ValueError(
            "voice.turn_based.tts is required when voice.turn_based.llm.emits_audio is false"
        )

    max_history_turns = int(turn_based_data.get("max_history_turns", 12))
    max_history_chars = int(turn_based_data.get("max_history_chars", 12000))
    keep_recent_turns = int(turn_based_data.get("keep_recent_turns", 6))
    pending_context_max_items = int(turn_based_data.get("pending_context_max_items", 16))
    pending_context_ttl_s = float(turn_based_data.get("pending_context_ttl_s", 120.0))
    max_tool_rounds = int(turn_based_data.get("max_tool_rounds", 6))

    if max_history_turns < 1:
        raise ValueError("voice.turn_based.max_history_turns must be >= 1")
    if keep_recent_turns < 0 or keep_recent_turns > max_history_turns:
        raise ValueError("voice.turn_based.keep_recent_turns must satisfy 0 <= keep_recent_turns <= max_history_turns")
    if max_history_chars < 200:
        raise ValueError("voice.turn_based.max_history_chars must be >= 200")
    if pending_context_max_items < 1:
        raise ValueError("voice.turn_based.pending_context_max_items must be >= 1")
    if pending_context_ttl_s <= 0.0:
        raise ValueError("voice.turn_based.pending_context_ttl_s must be positive")
    if max_tool_rounds < 1:
        raise ValueError("voice.turn_based.max_tool_rounds must be >= 1")

    turn_based_cfg = TurnBasedConfig(
        stt=tb_stt,
        history_stt=tb_history_stt,
        llm=tb_llm,
        tts=tb_tts,
        max_history_turns=max_history_turns,
        max_history_chars=max_history_chars,
        keep_recent_turns=keep_recent_turns,
        pending_context_max_items=pending_context_max_items,
        pending_context_ttl_s=pending_context_ttl_s,
        max_tool_rounds=max_tool_rounds,
    )

    return AppConfig(
        db=DatabaseConfig(path=db_path, busy_timeout_ms=busy_timeout),
        sampler=SamplerConfig(
            game_id=game_id,
            tick_hz=tick_hz,
            udp_host=udp_host,
            udp_port=udp_port,
            shm_stall_s=shm_stall_s,
            acc_broadcast=acc_broadcast,
            ac_app=ac_app,
            lmu=lmu,
        ),
        voice=VoiceConfig(
            strategy=voice_strategy,
            providers=providers_cfg,
            push_to_talk=PushToTalkConfig(
                source=ptt_source,
                key_binding=key_binding,
                wheel_device=wheel_device,
                wheel_button=wheel_button,
                min_clip_ms=min_clip_ms,
                max_clip_ms=max_clip_ms,
                pre_roll_ms=pre_roll_ms,
                tail_pad_ms=tail_pad_ms,
                silence_gate_enabled=silence_gate_enabled,
                min_rms_dbfs=min_rms_dbfs,
                min_snr_db=min_snr_db,
                max_gate_dbfs=max_gate_dbfs,
                min_speech_ms=min_speech_ms,
            ),
            realtime=RealtimeConfig(
                model=rt_model,
                voice=rt_voice,
                session_max_age_s=rt_session_max_age_s,
                endpoint=rt_endpoint,
            ),
            turn_based=turn_based_cfg,
            audio=AudioConfig(
                input_device=str(audio_data.get("input_device", "default")),
                output_device=str(audio_data.get("output_device", "default")),
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                duck_game_audio=bool(audio_data.get("duck_game_audio", False)),
                callouts_dir=Path(audio_data.get("callouts_dir", "assets/callouts")),
            ),
        ),
        log_level=log_level,
    )


def update_ptt_config(
    config_path: Path | str,
    *,
    key_binding: str | None = None,
    wheel_device: str | None = None,
    wheel_button: int | None = None,
    source: str | None = None,
) -> Path:
    """Update voice.push_to_talk settings in a YAML config file, creating it if needed."""
    path = Path(config_path)
    suffix = path.suffix.lower()
    if suffix not in {".yaml", ".yml"}:
        raise ValueError(
            f"Unsupported config format '{path.suffix}'; only YAML (.yaml/.yml) is supported"
        )
    normalized_source = source.strip().lower() if source is not None else None
    if normalized_source is not None and normalized_source not in _VALID_PTT_SOURCES:
        raise ValueError(
            f"Invalid push_to_talk.source '{source}'; expected one of {sorted(_VALID_PTT_SOURCES)}"
        )

    data: dict[str, Any] = _parse_config_file(path) if path.exists() else {}
    voice = data.setdefault("voice", {})
    if not isinstance(voice, dict):
        voice = {}
        data["voice"] = voice
    existing_strategy = str(voice.get("strategy", "realtime")).strip().lower()
    if normalized_source == "none" and existing_strategy != "realtime":
        raise ValueError(
            "voice.push_to_talk.source='none' (always-on) is only supported when voice.strategy is 'realtime'"
        )
    ptt = voice.setdefault("push_to_talk", {})
    if not isinstance(ptt, dict):
        ptt = {}
        voice["push_to_talk"] = ptt

    if normalized_source is not None:
        ptt["source"] = normalized_source
    elif "source" not in ptt:
        ptt["source"] = "both"

    if key_binding is not None:
        ptt["key_binding"] = key_binding
    elif "key_binding" not in ptt:
        ptt["key_binding"] = "F9"

    if wheel_device is not None:
        ptt["wheel_device"] = wheel_device
    if wheel_button is not None:
        ptt["wheel_button"] = int(wheel_button)

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to write YAML configuration files") from exc
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    return path
