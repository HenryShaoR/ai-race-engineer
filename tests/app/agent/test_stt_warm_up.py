"""Speech-to-text loads when the engineer starts; a model that cannot load is reported clearly then."""

from __future__ import annotations

import asyncio
import logging
import types
from unittest import mock

import pytest

from racing.app.agent.engineer import _collect_outcome
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.agent.voice.turn_based.providers.stt import LocalWhisperSTT


class _MissingModel:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        raise OSError("The cached snapshot is incomplete: model.bin is missing; the Hub could not be reached")


def test_a_model_that_cannot_load_says_what_to_do() -> None:
    with mock.patch.dict("sys.modules", {"faster_whisper": types.SimpleNamespace(WhisperModel=_MissingModel)}):
        stt = LocalWhisperSTT(model="large-v3-turbo", device="cpu")
        with pytest.raises(RuntimeError, match="connect to the internet once") as err:
            asyncio.run(stt.warm_up())
    assert "large-v3-turbo" in str(err.value) and "model.bin" in str(err.value)


class _Stt:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.warmed = False

    async def warm_up(self) -> None:
        self.warmed = True
        if self.fail:
            raise RuntimeError("no model")


def _backend(stt: _Stt) -> TurnBasedBackend:
    pipeline = types.SimpleNamespace(llm=types.SimpleNamespace(provider_schema="canonical"), stt=stt, history_stt=None)
    return TurnBasedBackend(pipeline, mock.MagicMock(), mock.MagicMock(), clock=lambda: 0.0)  # type: ignore[arg-type]


def test_start_warms_up_speech_to_text() -> None:
    stt = _Stt(fail=False)
    asyncio.run(_backend(stt).start([], "prompt"))
    assert stt.warmed


def test_a_failed_warm_up_is_logged_and_the_engineer_still_starts(caplog: pytest.LogCaptureFixture) -> None:
    stt = _Stt(fail=True)
    backend = _backend(stt)
    with caplog.at_level(logging.ERROR):
        asyncio.run(backend.start([], "prompt"))
    assert backend.is_started
    assert "Speech-to-text is not ready" in caplog.text


def test_an_unawaited_turn_failure_is_collected() -> None:
    async def main() -> None:
        fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        fut.add_done_callback(_collect_outcome)
        fut.set_exception(RuntimeError("stt failed"))
        await asyncio.sleep(0)
        assert fut.done()  # retrieved: no "Future exception was never retrieved" at shutdown

    asyncio.run(main())
