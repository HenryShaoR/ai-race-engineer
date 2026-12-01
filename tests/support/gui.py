"""Running GUI API scenarios against aiohttp's test server."""

from __future__ import annotations

import asyncio
import contextlib
from typing import AsyncIterator, Awaitable, Callable

from aiohttp.test_utils import TestClient, TestServer

from racing.gui.app import create_app
from racing.gui.settings import GuiSettings


@contextlib.asynccontextmanager
async def gui_client(settings: GuiSettings) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app(settings))) as client:
        yield client


def run_gui(settings: GuiSettings, scenario: Callable[[TestClient], Awaitable[None]]) -> None:
    """Run ``scenario`` against a GUI app built from ``settings``."""

    async def main() -> None:
        async with gui_client(settings) as client:
            await scenario(client)

    asyncio.run(main())
