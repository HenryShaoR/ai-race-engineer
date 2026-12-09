"""Configuration for the sampler and app processes, loaded from config.yaml.

Each section is a dataclass whose defaults are the defaults (written once); ``__post_init__``
normalises it and ``validate`` checks it. ``from_mapping`` builds a section from YAML using its
type hints (so loading has no per-key code), rejects unknown keys and validates each section.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, Union, get_args, get_origin, get_type_hints

from racing.common.games import GAMES

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

T = TypeVar("T", bound="DataclassInstance")

CONFIG_PATH = Path("config.yaml")


class Provider(StrEnum):
    """Who runs a voice model: a cloud API (its key under voice.providers) or an engine on this PC."""

    GEMINI = "gemini"
    OPENAI = "openai"
    OLLAMA = "ollama"
    OPENROUTER = "openrouter"
    FASTER_WHISPER = "faster_whisper"  # speech-to-text on this PC
    PIPER = "piper"  # text-to-speech on this PC


DEFAULT_REALTIME_MODEL = "gemini-4-live"
DEFAULT_GEMINI_VOICE = "Orus"
DEFAULT_OPENAI_VOICE = "cedar"
VALID_REALTIME_MODELS_BY_PROVIDER: dict[Provider, frozenset[str]] = {
    Provider.GEMINI: frozenset(
        {
            "gemini-4-live",
            "gemini-3.8-live",
            "gemini-3.1-flash-live-preview",
        }
    ),
    Provider.OPENAI: frozenset(
        {
            "gpt-realtime-2.1",
            "gpt-realtime-2.1-mini",
            "gpt-realtime-2",
            "gpt-realtime-1.5",
        }
    ),
}
REALTIME_MODEL_TO_PROVIDER: dict[str, Provider] = {
    model: provider
    for provider, models in VALID_REALTIME_MODELS_BY_PROVIDER.items()
    for model in models
}
VALID_STT_PROVIDERS = frozenset({Provider.GEMINI, Provider.OPENAI, Provider.FASTER_WHISPER})
VALID_LLM_PROVIDERS = frozenset({Provider.GEMINI, Provider.OPENAI, Provider.OLLAMA, Provider.OPENROUTER})
_NO_DEFAULT_MODEL_LLM_PROVIDERS = frozenset({Provider.OLLAMA, Provider.OPENROUTER})
VALID_TTS_PROVIDERS = frozenset({Provider.GEMINI, Provider.PIPER})
_VALID_LMU_SOURCES = frozenset({"builtin", "rf2_plugin"})
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
DEFAULT_VOICES = {Provider.GEMINI: DEFAULT_GEMINI_VOICE, Provider.OPENAI: DEFAULT_OPENAI_VOICE}
DEFAULT_TURN_BASED_LLM_MODELS = {
    Provider.GEMINI: "gemini-3.8-flash",
    Provider.OPENAI: "gpt-6-luna",
}
DEFAULT_TURN_BASED_STT_MODELS = {
    Provider.GEMINI: "gemini-3.5-transcribe",
    Provider.OPENAI: "gpt-transcribe",
}
DEFAULT_TURN_BASED_TTS_MODELS = {
    Provider.GEMINI: "gemini-3.8-flash-lite-tts",
}


def derive_realtime_provider(model: str) -> Provider:
    """Derive the realtime backend provider from a supported model identifier."""
    cleaned = str(model).strip()
    provider = REALTIME_MODEL_TO_PROVIDER.get(cleaned)
    if provider is None:
        raise ValueError(
            f"Invalid voice.realtime.model '{cleaned}'; "
            f"expected one of {sorted(REALTIME_MODEL_TO_PROVIDER)}"
        )
    return provider


# ---------------------------------------------------------------------- loading


def _auto(default: Any = None, **meta: Any) -> Any:
    """A field where ``auto`` (or null) means "read it from the game's own settings file"."""
    return field(default=default, metadata={"auto": True, **meta})


def _meta(default: Any = None, **meta: Any) -> Any:
    """A field with editor metadata: ``secret=True`` (never shown) or ``choices`` (the allowed values)."""
    return field(default=default, metadata=meta)


def _convert(hint: Any, value: Any, path: str, *, auto: bool = False) -> Any:
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, types.UnionType):
        if value is None or (auto and isinstance(value, str) and value.strip().lower() == "auto"):
            return None
        inner = [a for a in args if a is not type(None)]
        converted = _convert(inner[0], value, path)
        # An empty optional string is unset; for an auto field (a password) it is a real value.
        return None if isinstance(converted, str) and not converted and not auto else converted
    if isinstance(hint, type) and is_dataclass(hint):
        return from_mapping(hint, value, path)
    return _convert_leaf(hint, value, path)


def _convert_leaf(hint: Any, value: Any, path: str) -> Any:
    """A single value: bool, number, string, StrEnum member or path."""
    if hint is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{path} must be true or false, got {value!r}")
        return value
    if hint in (int, float):
        if isinstance(value, bool):
            raise ValueError(f"{path} must be a number, got {value!r}")
        try:
            return hint(value)
        except (TypeError, ValueError):
            raise ValueError(f"{path} must be a number, got {value!r}") from None
    if hint is str:
        return str(value).strip()
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        try:
            return hint(value.strip().lower() if isinstance(value, str) else value)
        except ValueError:
            name = path.removeprefix("config.")
            raise ValueError(f"Invalid {name} '{value}'; expected one of {sorted(m.value for m in hint)}") from None
    if hint is Path:
        return Path(value)
    return value


def from_mapping(cls: type[T], data: Any, path: str) -> T:
    """Build the config section ``cls`` from a YAML mapping (missing keys keep their default)."""
    if data is None:
        return cls()
    if not isinstance(data, Mapping):
        raise ValueError(f"{path} must be a mapping")
    hints = get_type_hints(cls)
    known = {f.name: f for f in fields(cls) if f.init}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ValueError(f"Unknown config key(s) under {path}: {', '.join(unknown)}")
    kwargs = {
        name: _convert(hints[name], value, f"{path}.{name}", auto=bool(known[name].metadata.get("auto")))
        for name, value in data.items()
    }
    section = cls(**kwargs)
    validate = getattr(section, "validate", None)
    if validate is not None:
        validate()
    return section


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _one_of(value: str | None, allowed: frozenset[str], name: str) -> None:
    _check(value in allowed, f"Invalid {name} '{value}'; expected one of {sorted(allowed)}")


# ---------------------------------------------------------------------- sections


@dataclass
class DatabaseConfig:
    """SQLite database configuration."""

    path: Path = Path("data/race_engineer.db")
    busy_timeout_ms: int = 5000


@dataclass
class ShmConfig:
    """Shared-memory transport."""

    # Re-open a block whose update counter has not changed for this long (s).
    stall_s: float = 2.0


@dataclass
class AccBroadcastConfig:
    """ACC broadcasting API (UDP) client settings. ``auto`` port/passwords = read broadcasting.json."""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int | None = _auto()
    password: str | None = _auto(secret=True)
    command_password: str | None = _auto(secret=True)
    update_ms: int = 250

    def validate(self) -> None:
        _check(self.update_ms > 0, "sampler.games.acc.broadcast.update_ms must be > 0")
        _check(self.port is None or 0 < self.port < 65536, "sampler.games.acc.broadcast.port must be 1-65535 or auto")


@dataclass
class AccGameConfig:
    broadcast: AccBroadcastConfig = field(default_factory=AccBroadcastConfig)


@dataclass
class AcAppConfig:
    """AC only: read the AiRaceEngineer in-game app's shared-memory block (other cars)."""

    enabled: bool = True


@dataclass
class AcGameConfig:
    app: AcAppConfig = field(default_factory=AcAppConfig)


@dataclass
class LmuConfig:
    """Le Mans Ultimate: which shared-memory export to read."""

    # builtin = LMU's own LMU_Data export (Settings > Gameplay > Enable Plugins);
    # rf2_plugin = TheIronWolf's rF2 plugin installed in LMU (fallback, not yet verified live).
    source: str = _meta("builtin", choices=_VALID_LMU_SOURCES)

    def __post_init__(self) -> None:
        self.source = self.source.strip().lower()

    def validate(self) -> None:
        _one_of(self.source, _VALID_LMU_SOURCES, "sampler.games.lmu.source")


@dataclass
class F1UdpConfig:
    """F1 UDP telemetry listener (the game's Settings > Telemetry UDP IP and port)."""

    host: str = "127.0.0.1"
    port: int = 20777

    def validate(self) -> None:
        _check(0 < self.port < 65536, "sampler.games.f1.udp.port must be 1-65535")


@dataclass
class F1GameConfig:
    """F1 25 / F1 26 (game_id f1, f1_25 and f1_26)."""

    udp: F1UdpConfig = field(default_factory=F1UdpConfig)


@dataclass
class GamesConfig:
    """Settings that only apply to one game."""

    ac: AcGameConfig = field(default_factory=AcGameConfig)
    acc: AccGameConfig = field(default_factory=AccGameConfig)
    f1: F1GameConfig = field(default_factory=F1GameConfig)
    lmu: LmuConfig = field(default_factory=LmuConfig)


@dataclass
class SamplerConfig:
    """Sampler loop and transport configuration."""

    game_id: str = _meta("auto", choices=frozenset(GAMES))
    tick_hz: float = 20.0
    shm: ShmConfig = field(default_factory=ShmConfig)
    games: GamesConfig = field(default_factory=GamesConfig)


class PttSource(StrEnum):
    """What the driver presses to talk; NONE keeps the microphone always on (realtime only)."""

    KEYBOARD = "keyboard"
    WHEEL = "wheel"
    BOTH = "both"
    NONE = "none"

    @property
    def uses_keyboard(self) -> bool:
        return self in (PttSource.KEYBOARD, PttSource.BOTH)

    @property
    def uses_wheel(self) -> bool:
        return self in (PttSource.WHEEL, PttSource.BOTH)


class BindTarget(StrEnum):
    """What a push-to-talk bind waits for: a keyboard key, a wheel button, or either."""

    KEYBOARD = "keyboard"
    WHEEL = "wheel"
    ANY = "any"

    @classmethod
    def parse(cls, raw: str) -> BindTarget:
        try:
            return cls(raw.strip().lower())
        except ValueError:
            raise ValueError(f"Invalid bind target '{raw}'; expected one of {sorted(t.value for t in cls)}") from None

    @property
    def listens_to_keyboard(self) -> bool:
        return self in (BindTarget.KEYBOARD, BindTarget.ANY)

    @property
    def listens_to_wheel(self) -> bool:
        return self in (BindTarget.WHEEL, BindTarget.ANY)


@dataclass
class PushToTalkConfig:
    """Push-to-talk hotkey, wheel button, and clip-window configuration."""

    source: PttSource = _meta(PttSource.BOTH, choices=frozenset(PttSource))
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

    def __post_init__(self) -> None:
        self.source = PttSource(self.source)

    def validate(self) -> None:
        _check(
            min(self.min_clip_ms, self.pre_roll_ms, self.tail_pad_ms, self.min_speech_ms) >= 0,
            "Push-to-talk durations (min_clip_ms, pre_roll_ms, tail_pad_ms, min_speech_ms) must be >= 0",
        )
        _check(self.max_clip_ms >= self.min_clip_ms, "push_to_talk.max_clip_ms must be >= min_clip_ms")
        _check(self.min_snr_db >= 0.0, "push_to_talk.min_snr_db must be >= 0.0")
        _check(self.min_rms_dbfs <= self.max_gate_dbfs <= 0.0,
               "push_to_talk must satisfy min_rms_dbfs <= max_gate_dbfs <= 0.0")

    @property
    def is_always_on(self) -> bool:
        """Return True when PTT gating is disabled (always-on mic for realtime strategy)."""
        return self.source is PttSource.NONE


@dataclass
class AudioConfig:
    """Audio input/output device and PCM format configuration."""

    input_device: str = "default"
    output_device: str = "default"
    sample_rate_hz: int = 16000
    channels: int = 1
    duck_game_audio: bool = False
    callouts_dir: Path = Path("assets/callouts")

    def validate(self) -> None:
        _check(self.sample_rate_hz > 0, "voice.audio.sample_rate_hz must be positive")
        _check(self.channels in (1, 2), "voice.audio.channels must be 1 or 2")


@dataclass
class ProviderCredentialsConfig:
    """Shared API credentials and optional base URL override for a voice model provider."""

    api_key: str | None = _meta(None, secret=True)
    base_url: str | None = None


@dataclass
class VoiceProvidersConfig:
    """Shared provider credentials and endpoints used across realtime and turn-based backends."""

    gemini: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)
    openai: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)
    ollama: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)
    openrouter: ProviderCredentialsConfig = field(default_factory=ProviderCredentialsConfig)

    def get(self, provider: Provider) -> ProviderCredentialsConfig:
        """The API credentials of a configured provider (Gemini, OpenAI, Ollama, or OpenRouter)."""
        creds = {
            Provider.GEMINI: self.gemini,
            Provider.OPENAI: self.openai,
            Provider.OLLAMA: self.ollama,
            Provider.OPENROUTER: self.openrouter,
        }.get(provider)
        if creds is None:
            raise ValueError(f"Voice provider '{provider}' runs locally and has no API credentials")
        return creds


# Stands for "the provider's default voice" until __post_init__ resolves it.
_PROVIDER_DEFAULT_VOICE = "<provider default>"


@dataclass
class RealtimeConfig:
    """Realtime voice model transport configuration."""

    model: str = _meta(DEFAULT_REALTIME_MODEL, choices=frozenset(REALTIME_MODEL_TO_PROVIDER))
    # Omitted: the provider's default voice; null: no voice setting.
    voice: str | None = _PROVIDER_DEFAULT_VOICE
    session_max_age_s: float = 540.0
    endpoint: str | None = None

    def __post_init__(self) -> None:
        if self.voice == _PROVIDER_DEFAULT_VOICE:
            provider = REALTIME_MODEL_TO_PROVIDER.get(self.model)
            self.voice = DEFAULT_VOICES.get(provider) if provider is not None else None

    def validate(self) -> None:
        derive_realtime_provider(self.model)  # raises for an unsupported model
        _check(self.session_max_age_s > 0, "voice.realtime.session_max_age_s must be positive")

    @property
    def provider(self) -> Provider:
        """The provider that runs ``model``."""
        return derive_realtime_provider(self.model)


@dataclass
class TurnBasedSTTConfig:
    """Speech-to-text stage configuration for TurnBasedBackend."""

    provider: Provider = _meta(Provider.GEMINI, choices=VALID_STT_PROVIDERS)
    # None: the provider's default model.
    model: str | None = None
    language: str | None = None
    endpoint: str | None = None

    def __post_init__(self) -> None:
        self.provider = Provider(self.provider)
        if self.model is None:
            self.model = DEFAULT_TURN_BASED_STT_MODELS.get(self.provider)

    def validate(self) -> None:
        _one_of(self.provider, VALID_STT_PROVIDERS, "voice.turn_based.stt.provider")


@dataclass
class TurnBasedLLMConfig:
    """Streaming LLM stage configuration for TurnBasedBackend."""

    provider: Provider = _meta(Provider.GEMINI, choices=VALID_LLM_PROVIDERS)
    # None: the provider's default model.
    model: str | None = None
    accepts_audio: bool = False
    emits_audio: bool = False
    voice: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    endpoint: str | None = None

    def __post_init__(self) -> None:
        self.provider = Provider(self.provider)
        if self.model is None:
            self.model = DEFAULT_TURN_BASED_LLM_MODELS.get(self.provider)

    def validate(self) -> None:
        _one_of(self.provider, VALID_LLM_PROVIDERS, "voice.turn_based.llm.provider")
        _check(
            self.provider not in _NO_DEFAULT_MODEL_LLM_PROVIDERS or bool(self.model and self.model.strip()),
            f"voice.turn_based.llm.model is required when provider is '{self.provider}'",
        )
        _check(
            self.provider not in _NO_DEFAULT_MODEL_LLM_PROVIDERS or not (self.accepts_audio or self.emits_audio),
            f"voice.turn_based.llm.accepts_audio/emits_audio are not supported for provider '{self.provider}' (text only)",
        )
        _check(self.max_output_tokens is None or self.max_output_tokens > 0,
               "voice.turn_based.llm.max_output_tokens must be positive")


@dataclass
class TurnBasedTTSConfig:
    """Text-to-speech stage configuration for TurnBasedBackend."""

    provider: Provider = _meta(Provider.GEMINI, choices=VALID_TTS_PROVIDERS)
    # None: the provider's default model.
    model: str | None = None
    voice: str | None = None
    endpoint: str | None = None

    def __post_init__(self) -> None:
        self.provider = Provider(self.provider)
        if self.model is None:
            self.model = DEFAULT_TURN_BASED_TTS_MODELS.get(self.provider)

    def validate(self) -> None:
        _one_of(self.provider, VALID_TTS_PROVIDERS, "voice.turn_based.tts.provider")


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

    def validate(self) -> None:
        _check(self.llm.accepts_audio or self.stt is not None,
               "voice.turn_based.stt is required when voice.turn_based.llm.accepts_audio is false")
        _check(self.llm.emits_audio or self.tts is not None,
               "voice.turn_based.tts is required when voice.turn_based.llm.emits_audio is false")
        _check(self.max_history_turns >= 1, "voice.turn_based.max_history_turns must be >= 1")
        _check(0 <= self.keep_recent_turns <= self.max_history_turns,
               "voice.turn_based.keep_recent_turns must satisfy 0 <= keep_recent_turns <= max_history_turns")
        _check(self.max_history_chars >= 200, "voice.turn_based.max_history_chars must be >= 200")
        _check(self.pending_context_max_items >= 1, "voice.turn_based.pending_context_max_items must be >= 1")
        _check(self.pending_context_ttl_s > 0.0, "voice.turn_based.pending_context_ttl_s must be positive")
        _check(self.max_tool_rounds >= 1, "voice.turn_based.max_tool_rounds must be >= 1")


class VoiceStrategy(StrEnum):
    """How the engineer talks: one speech-to-speech model, or speech-to-text -> LLM -> text-to-speech."""

    REALTIME = "realtime"
    TURN_BASED = "turn_based"


@dataclass
class VoiceConfig:
    """Top-level voice agent configuration."""

    strategy: VoiceStrategy = _meta(VoiceStrategy.REALTIME, choices=frozenset(VoiceStrategy))
    providers: VoiceProvidersConfig = field(default_factory=VoiceProvidersConfig)
    push_to_talk: PushToTalkConfig = field(default_factory=PushToTalkConfig)
    realtime: RealtimeConfig = field(default_factory=RealtimeConfig)
    turn_based: TurnBasedConfig = field(default_factory=TurnBasedConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)

    def __post_init__(self) -> None:
        self.strategy = VoiceStrategy(self.strategy)

    def validate(self) -> None:
        _check(not (self.push_to_talk.is_always_on and self.strategy is not VoiceStrategy.REALTIME),
               "voice.push_to_talk.source='none' (always-on) is only supported when voice.strategy is 'realtime'")


@dataclass
class GuiConfig:
    """Local web GUI (``racing-gui``): where it listens and where replays go."""

    host: str = "127.0.0.1"
    port: int = 8765
    # Open the GUI in the default browser on start.
    open_browser: bool = True
    # Start the sampler (on the live game) and the engineer when racing-gui starts.
    autostart: bool = True
    # Replays started from the GUI write here, so they stay out of the race history in db.path.
    replay_db_path: Path = Path("data/gui_replay.db")
    # Where the GUI lists .rec recordings from.
    recordings_dir: Path = Path("data")
    # Listening on anything but localhost lets every device on the network start and stop the
    # processes and edit the config: it has to be turned on explicitly.
    allow_remote: bool = False

    def validate(self) -> None:
        _check(0 < self.port < 65536, "gui.port must be 1-65535")
        local = self.host in {"127.0.0.1", "localhost", "::1"}
        _check(local or self.allow_remote, f"gui.host '{self.host}' is not local; set gui.allow_remote: true")


@dataclass
class AppConfig:
    """Top-level configuration shared by sampler and app."""

    db: DatabaseConfig = field(default_factory=DatabaseConfig)
    sampler: SamplerConfig = field(default_factory=SamplerConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    gui: GuiConfig = field(default_factory=GuiConfig)
    log_level: str = _meta("INFO", choices=_VALID_LOG_LEVELS)

    def __post_init__(self) -> None:
        self.log_level = self.log_level.upper()


# ---------------------------------------------------------------------- files


def require_yaml_path(path: Path) -> None:
    if path.suffix.lower() not in {".yaml", ".yml"}:
        raise ValueError(f"Unsupported config format '{path.suffix}'; only YAML (.yaml/.yml) is supported")


def yaml_module() -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to read and write YAML configuration files") from exc
    return yaml


def _parse_config_file(path: Path) -> dict[str, Any]:
    require_yaml_path(path)
    loaded = yaml_module().safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def load_app_config() -> AppConfig:
    """Load configuration from the hardcoded centralised config.yaml (or defaults if absent)."""
    return load_config(CONFIG_PATH) if CONFIG_PATH.exists() else load_config()


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load configuration from an optional YAML file."""
    if path is None:
        return AppConfig()
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(cfg_path)
    return from_mapping(AppConfig, _parse_config_file(cfg_path), "config")


def update_ptt_config(
    config_path: Path | str,
    *,
    key_binding: str | None = None,
    wheel_device: str | None = None,
    wheel_button: int | None = None,
    source: str | None = None,
) -> Path:
    """Update voice.push_to_talk settings in a YAML config file, creating it if needed.

    The updated file is validated by loading it, so an invalid result is never written.
    """
    from racing.common.config_file import read_raw, update_config  # config_file builds on this module

    path = Path(config_path)
    require_yaml_path(path)
    voice = read_raw(path).get("voice")
    ptt = voice.get("push_to_talk") if isinstance(voice, dict) else None
    current = ptt if isinstance(ptt, dict) else {}
    updates = {"source": source.strip().lower() if source is not None else None, "key_binding": key_binding,
               "wheel_device": wheel_device, "wheel_button": int(wheel_button) if wheel_button is not None else None}
    values = {key: value for key, value in updates.items() if value is not None}
    for key, default in (("source", PttSource.BOTH.value), ("key_binding", "F9")):
        if key not in values and key not in current:
            values[key] = default
    return update_config(path, {f"voice.push_to_talk.{key}": value for key, value in values.items()}).path
