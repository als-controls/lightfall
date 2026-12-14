"""adaptive_experiment refuses to start without a usable Tiled session key.

Regression for 2026-12-03: the session key had expired, the plan sent bind_run
with tiled_api_key=None, and Tsuchinoko fell into an interactive device-code
login and 401s instead of the plan failing up front.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from loguru import logger

from lightfall.acquire.plans import adaptive
from lightfall.auth.service_key import MintedKey
from lightfall.auth.session import SessionManager


@pytest.fixture(autouse=True)
def _reset(qapp):
    SessionManager.reset()
    yield
    SessionManager.reset()


@pytest.fixture
def nats(monkeypatch):
    """IPC available; the bridge must never be built when the guard refuses."""
    monkeypatch.setattr("lightfall.ipc.service.get_ipc_service", lambda: object())
    bridge_cls = MagicMock(name="NATSPlanBridge")
    monkeypatch.setattr("lightfall.acquire.nats_bridge.NATSPlanBridge", bridge_cls)
    return bridge_cls


def _cache_tiled(expires_in_s: float) -> MintedKey:
    key = MintedKey(secret="k" * 40, first_eight="kkkkkkkk",
                    expires_at=datetime.now(UTC) + timedelta(seconds=expires_in_s),
                    scopes=("inherit",), note="t")
    SessionManager.get_instance()._service_keys["tiled"] = key
    return key


def _start(**kw):
    plan = adaptive.adaptive_experiment(detectors=[MagicMock()], motors=[MagicMock()], **kw)
    return next(plan)


def test_refuses_without_a_tiled_key(nats):
    with pytest.raises(adaptive.TiledKeyUnavailable, match="none is cached"):
        _start()
    nats.assert_not_called()  # nothing subscribed or published


def test_refuses_with_an_expired_tiled_key(nats):
    _cache_tiled(-60)
    with pytest.raises(adaptive.TiledKeyUnavailable, match="expired at .*Sign in"):
        _start()
    nats.assert_not_called()


def test_warns_when_key_expires_before_timeout():
    _cache_tiled(120)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        key = adaptive._require_tiled_key(timeout=300)
    finally:
        logger.remove(sink)
    assert key.first_eight == "kkkkkkkk"
    assert any("expires in" in m and "300 s target timeout" in m for m in lines)
    assert not any("k" * 40 in m for m in lines)  # never the secret


def test_valid_key_passes_quietly_and_is_leased():
    _cache_tiled(7 * 86400)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        adaptive._require_tiled_key(timeout=300)
        _url, api_key, _proxy = adaptive._get_tiled_credentials()
    finally:
        logger.remove(sink)
    assert lines == []
    assert api_key == "k" * 40
    # Handed to Tsuchinoko, so it must survive revoke_unleased_service_keys at exit.
    assert "tiled" in SessionManager.get_instance()._leased_services
