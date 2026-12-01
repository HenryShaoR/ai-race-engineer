"""racing-gui startup: the URLs it prints."""

from __future__ import annotations

from racing.gui.main import listen_urls


def test_listening_on_all_interfaces_lists_each_lan_address() -> None:
    urls = listen_urls("0.0.0.0", 8765, lan_addresses=lambda: ["192.168.1.20"])
    assert urls == ["http://127.0.0.1:8765/", "http://192.168.1.20:8765/"]


def test_a_specific_host_is_used_as_is() -> None:
    assert listen_urls("127.0.0.1", 8765) == ["http://127.0.0.1:8765/"]
