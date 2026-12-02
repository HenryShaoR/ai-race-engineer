"""Who may do what: the host (the PC running the GUI) has full access, every other device only views.

Each request gets a ``Role`` from the app's ``AccessPolicy``. API and WebSocket handlers are
host-only unless marked ``@viewer_allowed``, so a new route is closed to viewers until someone
decides it is safe to show: viewers see live and past telemetry, never the controls, the
configuration, the radio, process logs or file paths.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from enum import StrEnum
from typing import Any, TypeVar

from aiohttp import web

F = TypeVar("F", bound=Callable[..., Any])

_VIEWER_ALLOWED = "__racing_viewer_allowed__"


class Role(StrEnum):
    HOST = "host"  # the PC running the GUI: everything
    VIEWER = "viewer"  # another device on the network: live and past telemetry, read only

    @property
    def is_host(self) -> bool:
        return self is Role.HOST


def viewer_allowed(handler: F) -> F:
    """Open a read-only handler to viewers (everything else is host-only)."""
    setattr(handler, _VIEWER_ALLOWED, True)
    return handler


def is_viewer_allowed(handler: Callable[..., Any]) -> bool:
    return bool(getattr(handler, _VIEWER_ALLOWED, False))


class AccessPolicy:
    """The host is the PC the GUI runs on (a loopback address); any other address views."""

    def role(self, request: web.Request) -> Role:
        try:
            local = ipaddress.ip_address(request.remote or "").is_loopback
        except ValueError:
            local = False
        return Role.HOST if local else Role.VIEWER


class FixedRole(AccessPolicy):
    """Every request has the same role (tests, and a GUI that must be view-only everywhere)."""

    def __init__(self, role: Role) -> None:
        self._role = role

    def role(self, request: web.Request) -> Role:
        return self._role
