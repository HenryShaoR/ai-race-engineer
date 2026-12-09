"""config_schema: every loadable field is described, secrets are marked and hidden."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import get_type_hints

from racing.common import config as cfgmod
from racing.common.config import AppConfig
from racing.common.config_schema import config_schema, get_path, mask_secrets, secret_paths
from racing.common.config_schema import unwrap_optional as unwrap


def _leaf_paths(cls: type, prefix: str = "") -> set[str]:
    hints = get_type_hints(cls)
    out: set[str] = set()
    for f in fields(cls):
        inner, _ = unwrap(hints[f.name])
        if isinstance(inner, type) and is_dataclass(inner):
            out |= _leaf_paths(inner, f"{prefix}{f.name}.")
        else:
            out.add(f"{prefix}{f.name}")
    return out


def _schema_leaves(node: dict, prefix: str = "") -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name, child in node["fields"].items():
        if child["type"] == "object":
            out |= _schema_leaves(child, f"{prefix}{name}.")
        else:
            out[f"{prefix}{name}"] = child
    return out


SCHEMA = config_schema()
LEAVES = _schema_leaves(SCHEMA)


def test_every_config_field_is_in_the_schema() -> None:
    assert set(LEAVES) == _leaf_paths(AppConfig)
    assert "sampler.games.f1.udp.port" in LEAVES
    assert "sampler.udp_port" not in LEAVES


def test_types_defaults_and_optional_sections() -> None:
    assert LEAVES["sampler.games.f1.udp.port"] == {"type": "int", "nullable": False, "default": 20777}
    assert LEAVES["db.path"]["type"] == "path" and LEAVES["db.path"]["default"] == "data/race_engineer.db"
    assert LEAVES["sampler.games.acc.broadcast.port"]["auto"] is True
    assert SCHEMA["fields"]["sampler"]["fields"]["games"]["fields"]["ac"]["doc"] == ""  # no docstring
    assert SCHEMA["fields"]["sampler"]["doc"] == "Sampler loop and transport configuration."
    history = SCHEMA["fields"]["voice"]["fields"]["turn_based"]["fields"]["history_stt"]
    assert history["type"] == "object" and history["nullable"] and history["default_null"]


def test_choices_are_the_sets_validation_uses() -> None:
    assert LEAVES["voice.strategy"]["choices"] == sorted(cfgmod.VoiceStrategy)
    assert LEAVES["voice.push_to_talk.source"]["choices"] == sorted(cfgmod.PttSource)
    assert LEAVES["voice.turn_based.tts.provider"]["choices"] == sorted(cfgmod.VALID_TTS_PROVIDERS)
    assert LEAVES["voice.realtime.model"]["choices"] == sorted(cfgmod.REALTIME_MODEL_TO_PROVIDER)
    assert "f1_25" in LEAVES["sampler.game_id"]["choices"]
    assert SCHEMA["games_index"]["f1_26"] == "f1" and SCHEMA["games_index"]["rf2"] is None


def test_secrets_are_marked_and_have_no_default() -> None:
    assert set(secret_paths(SCHEMA)) == {
        "voice.providers.gemini.api_key", "voice.providers.openai.api_key",
        "voice.providers.ollama.api_key", "voice.providers.openrouter.api_key",
        "sampler.games.acc.broadcast.password", "sampler.games.acc.broadcast.command_password",
    }
    for path in secret_paths(SCHEMA):
        assert "default" not in LEAVES[path]


def test_mask_secrets_hides_values_but_says_whether_they_are_set() -> None:
    data = {"voice": {"providers": {"gemini": {"api_key": "AQ.secret"}, "openai": {"api_key": None}}}, "log_level": "INFO"}
    masked = mask_secrets(data)
    assert get_path(masked, "voice.providers.gemini.api_key") == (True, {"__secret__": True, "set": True})
    assert get_path(masked, "voice.providers.openai.api_key") == (True, {"__secret__": True, "set": False})
    assert "AQ.secret" not in repr(masked)
    assert data["voice"]["providers"]["gemini"]["api_key"] == "AQ.secret"  # the input is untouched
