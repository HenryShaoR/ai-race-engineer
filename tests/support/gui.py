"""Running GUI API scenarios against aiohttp's test server."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable

from aiohttp.test_utils import TestClient, TestServer

from racing.gui.access import AccessPolicy
from racing.gui.app import create_app
from racing.gui.settings import GuiSettings


@contextlib.asynccontextmanager
async def gui_client(settings: GuiSettings, access: AccessPolicy | None = None) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app(settings, access=access))) as client:
        yield client


def run_gui(
    settings: GuiSettings, scenario: Callable[[TestClient], Awaitable[None]], access: AccessPolicy | None = None
) -> None:
    """Run ``scenario`` against a GUI app built from ``settings`` (``access``: who is host, who views)."""

    async def main() -> None:
        async with gui_client(settings, access) as client:
            await scenario(client)

    asyncio.run(main())
