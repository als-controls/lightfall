"""Loopback URLs are never proxied, even with the proxy enabled for everything."""

import pytest

from lightfall.ui.preferences.proxy_settings import ProxySettingsProvider


@pytest.fixture
def proxy_everything(monkeypatch):
    monkeypatch.setattr(ProxySettingsProvider, "is_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(ProxySettingsProvider, "get_proxy_url",
                        staticmethod(lambda: "socks5://localhost:1080"))


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/api", "http://localhost:5000",
                                 "http://[::1]:8000", "http://127.0.1.1/x"])
def test_loopback_is_never_proxied(proxy_everything, url):
    assert ProxySettingsProvider.should_use_proxy_for_url(url) is None


def test_other_hosts_still_proxied(proxy_everything):
    assert ProxySettingsProvider.should_use_proxy_for_url(
        "https://bcgtiled.lbl.gov") == "socks5://localhost:1080"
