"""racing-gui startup: the URLs it prints."""

from __future__ import annotations

from unittest import mock

from racing.gui import main as gui_main


def test_listening_on_all_interfaces_lists_each_lan_address_with_the_token() -> None:
    with mock.patch.object(gui_main, "_lan_addresses", return_value=["192.168.1.20"]):
        assert gui_main._urls("0.0.0.0", 8765, "tok") == [
            "http://127.0.0.1:8765/?token=tok",
            "http://192.168.1.20:8765/?token=tok",
        ]


def test_a_specific_host_is_used_as_is() -> None:
    assert gui_main._urls("127.0.0.1", 8765, None) == ["http://127.0.0.1:8765/"]
