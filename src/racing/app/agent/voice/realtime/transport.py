"""Async WebSocket transport abstraction and aiohttp implementation for realtime backends."""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

logger = logging.getLogger("racing.app.agent.voice.transport")
_SENSITIVE_QUERY_KEYS = frozenset({"key", "api_key", "apikey", "token", "access_token"})


def redact_ws_url(url: str) -> str:
    """Mask sensitive query parameter values (such as API keys) before logging a WebSocket URL."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    masked = [
        (k, "***" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
        for k, v in pairs
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(masked), parts.fragment))


class WebSocketTransport(ABC):
    """Minimal JSON-over-WebSocket transport interface."""

    @property
    @abstractmethod
    def connected(self) -> bool:
        """Return True while the WebSocket connection is open."""

    @abstractmethod
    async def connect(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Open a WebSocket connection to the target URL."""

    @abstractmethod
    async def send_json(self, payload: Mapping[str, Any]) -> None:
        """Serialize and send one JSON message."""

    @abstractmethod
    async def receive_json(self) -> dict[str, Any] | None:
        """Receive and decode the next JSON message, returning None on clean close."""

    @abstractmethod
    async def close(self) -> None:
        """Close the WebSocket connection and free underlying session resources."""


TransportFactory = Callable[[], WebSocketTransport]


class AiohttpWebSocketTransport(WebSocketTransport):
    """Live async WebSocket transport backed by aiohttp."""

    def __init__(self, *, heartbeat_s: float | None = 20.0) -> None:
        self._heartbeat_s = heartbeat_s
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def connect(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        await self.close()
        safe_url = redact_ws_url(url)
        logger.info("Connecting WebSocket %s", safe_url)
        session = aiohttp.ClientSession()
        try:
            ws = await session.ws_connect(
                url,
                headers=dict(headers or {}),
                heartbeat=self._heartbeat_s,
            )
        except Exception:
            logger.exception("WebSocket connection failed for %s", safe_url)
            await session.close()
            raise
        self._session = session
        self._ws = ws
        logger.info("WebSocket connected: %s", safe_url)

    async def send_json(self, payload: Mapping[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise RuntimeError("WebSocket is not connected")
        await self._ws.send_str(json.dumps(payload))

    async def receive_json(self) -> dict[str, Any] | None:
        if self._ws is None or self._ws.closed:
            return None
        while True:
            msg = await self._ws.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                decoded = json.loads(msg.data)
                return decoded if isinstance(decoded, dict) else {"value": decoded}
            if msg.type == aiohttp.WSMsgType.BINARY:
                decoded = json.loads(msg.data.decode("utf-8"))
                return decoded if isinstance(decoded, dict) else {"value": decoded}
            if msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
            ):
                code = self._ws.close_code
                reason = msg.extra
                if code is not None and code not in (1000, 1001):
                    logger.warning(
                        "WebSocket closed abnormally by peer (type=%s, close_code=%s, extra=%s)",
                        msg.type.name,
                        code,
                        reason,
                    )
                    raise RuntimeError(f"WebSocket closed by peer (code={code}, reason={reason})")
                logger.info(
                    "WebSocket closed by peer (type=%s, close_code=%s, extra=%s)",
                    msg.type.name,
                    code,
                    reason,
                )
                return None
            if msg.type == aiohttp.WSMsgType.ERROR:
                err = self._ws.exception()
                logger.error("WebSocket error received: %s", err)
                raise RuntimeError(f"WebSocket error: {err}")

    async def close(self) -> None:
        if self._ws is not None and not self._ws.closed:
            logger.debug("Closing WebSocket transport")
            await self._ws.close()
        self._ws = None
        if self._session is not None:
            await self._session.close()
            self._session = None
