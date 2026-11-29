"""The voice catalog agrees with what the config accepts."""

from __future__ import annotations

from racing.common import config as cfgmod
from racing.common.voice_catalog import voice_catalog


def test_providers_match_the_config_choices() -> None:
    catalog = voice_catalog()
    assert set(catalog["stt_models"]) == cfgmod._VALID_STT_PROVIDERS
    assert set(catalog["llm_models"]) == cfgmod._VALID_LLM_PROVIDERS
    assert set(catalog["tts_models"]) == cfgmod._VALID_TTS_PROVIDERS
    assert {m for ms in catalog["realtime_models"].values() for m in ms} == set(cfgmod.REALTIME_MODEL_TO_PROVIDER)


def test_defaults_are_in_the_lists() -> None:
    catalog = voice_catalog()
    for provider, model in catalog["defaults"]["stt"].items():
        assert model in catalog["stt_models"][provider]
    for provider, model in catalog["defaults"]["llm"].items():
        assert model in [m["model"] for m in catalog["llm_models"][provider]]
    assert catalog["defaults"]["tts"]["gemini"] in catalog["tts_models"]["gemini"]
    for provider, voice in catalog["defaults"]["voice"].items():
        assert voice in catalog["voices"][provider]
    assert set(catalog["voice_docs"]) == set(catalog["voices"])
    assert cfgmod.DEFAULT_GEMINI_VOICE in catalog["voices"]["gemini"]
    assert cfgmod.DEFAULT_OPENAI_VOICE in catalog["voices"]["openai"]
