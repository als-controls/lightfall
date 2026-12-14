"""Service-key lifetime visibility: granted-vs-requested logging, expiry
announcements, the 401 hint, and the auth log sink."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from loguru import logger

from lightfall.auth.service_key import MintedKey, _log_granted_lifetime, mint_service_key
from lightfall.auth.session import SessionManager


@pytest.fixture(autouse=True)
def _reset(qapp):
    SessionManager.reset()
    yield
    SessionManager.reset()


@pytest.fixture
def log_lines():
    lines: list[tuple[str, str]] = []
    sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])),
                      level="INFO")
    yield lines
    logger.remove(sink)


def _key(secret="abcdefgh" + "x" * 32, *, expires_in_s: float | None = 3600) -> MintedKey:
    expires = None if expires_in_s is None else datetime.now(UTC) + timedelta(seconds=expires_in_s)
    return MintedKey(secret=secret, first_eight=secret[:8], expires_at=expires,
                     scopes=(), note="t")


# --- B: requested vs granted ------------------------------------------------

def test_granted_shorter_than_requested_warns(log_lines):
    t0 = datetime.now(UTC)
    _log_granted_lifetime("https://t/api/v1/auth/apikey",
                          _key(expires_in_s=3600), requested_s=604800, requested_at=t0)
    info = [m for lvl, m in log_lines if lvl == "INFO"]
    warn = [m for lvl, m in log_lines if lvl == "WARNING"]
    assert any("requested=604800s" in m and ("granted=3599s" in m or "granted=3600s" in m)
               for m in info)
    assert len(warn) == 1 and "capped" in warn[0]


def test_granted_as_requested_does_not_warn(log_lines):
    t0 = datetime.now(UTC)
    _log_granted_lifetime("u", _key(expires_in_s=604800), requested_s=604800, requested_at=t0)
    assert not [m for lvl, m in log_lines if lvl == "WARNING"]


def test_mint_logs_first_eight_never_the_secret(monkeypatch, log_lines):
    secret = "SECRETSECRET" + "z" * 30
    expires = (datetime.now(UTC) + timedelta(seconds=3600)).isoformat()

    def fake_post(url, **kw):
        assert kw["json"]["expires_in"] == 604800
        return httpx.Response(200, json={"secret": secret, "first_eight": secret[:8],
                                         "expiration_time": expires, "scopes": ["inherit"]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr("lightfall.auth.service_key.httpx.post", fake_post)
    mint_service_key("https://t/api/v1", "bearer", expires_in=604800, scopes=["inherit"], note="n")
    text = "\n".join(m for _, m in log_lines)
    assert secret not in text and "Bearer bearer" not in text
    assert "first_eight=SECRETSE" in text and "requested=604800s" in text
    assert any(lvl == "WARNING" for lvl, _ in log_lines)  # 1 h granted for 7 d requested


# --- C: expiry announcements ------------------------------------------------

def _signals(sm):
    expiring, expired = [], []
    sm.service_key_expiring.connect(lambda s, t: expiring.append(s))
    sm.service_key_expired.connect(lambda s, t: expired.append(s))
    return expiring, expired


def test_expiring_and_expired_each_announced_once():
    sm = SessionManager.get_instance()
    expiring, expired = _signals(sm)
    sm._service_keys["tiled"] = _key(expires_in_s=10 * 60)       # inside the 15 min window
    sm._service_keys["logbook"] = _key("loglogxx" + "y" * 32, expires_in_s=3600)

    sm.check_service_key_expiry()
    sm.check_service_key_expiry()
    assert expiring == ["tiled"] and expired == []

    later = datetime.now(UTC) + timedelta(minutes=11)
    sm.check_service_key_expiry(now=later)
    sm.check_service_key_expiry(now=later)
    assert expired == ["tiled"]


def test_new_key_after_relogin_is_announced_again():
    sm = SessionManager.get_instance()
    expiring, _ = _signals(sm)
    sm._service_keys["tiled"] = _key(expires_in_s=60)
    sm.check_service_key_expiry()
    sm._service_keys["tiled"] = _key("newkeyxx" + "n" * 32, expires_in_s=60)
    sm.check_service_key_expiry()
    assert expiring == ["tiled", "tiled"]


def test_no_expiry_reported_is_never_announced():
    sm = SessionManager.get_instance()
    expiring, expired = _signals(sm)
    sm._service_keys["tiled"] = _key(expires_in_s=None)
    sm.check_service_key_expiry(now=datetime.now(UTC) + timedelta(days=30))
    assert expiring == [] and expired == []


def test_401_with_expired_key_says_sign_in_again(log_lines):
    from lightfall.auth.service_key_auth import ServiceKeyAuth

    sm = SessionManager.get_instance()
    _, expired = _signals(sm)
    sm._service_keys["tiled"] = _key(expires_in_s=-5)

    transport = httpx.MockTransport(lambda req: httpx.Response(
        401, json={"detail": "Requires scopes ['read:metadata']. Request had scopes []"}))
    with httpx.Client(transport=transport, auth=ServiceKeyAuth("tiled")) as client:
        r = client.get("https://tiled.test/api/v1/metadata/")
    assert r.status_code == 401
    assert "Authorization" not in r.request.headers  # expired key is not sent
    assert expired == ["tiled"]
    assert any("expired" in m and "Sign in to Lightfall again" in m for _, m in log_lines)


def test_401_with_valid_key_is_not_called_expiry():
    from lightfall.auth.service_key_auth import ServiceKeyAuth

    sm = SessionManager.get_instance()
    _, expired = _signals(sm)
    sm._service_keys["tiled"] = _key(expires_in_s=3600)
    transport = httpx.MockTransport(lambda req: httpx.Response(401))
    with httpx.Client(transport=transport, auth=ServiceKeyAuth("tiled")) as client:
        client.get("https://tiled.test/x")
    assert expired == []


# --- auth log sink -----------------------------------------------------------

def test_auth_log_sink_keeps_auth_records_and_redacts(tmp_path):
    from lightfall.auth import log_sink

    path = tmp_path / "auth.log"
    log_sink.remove_auth_log_sink()
    assert log_sink.add_auth_log_sink(path) is not None
    try:
        logger.bind().patch(lambda r: r.update(name="lightfall.auth.session")).info(
            "minted first_eight=abcd1234 header Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig")
        logger.patch(lambda r: r.update(name="lightfall.devices.catalog")).info("not auth")
        logger.complete()
    finally:
        log_sink.remove_auth_log_sink()
    text = path.read_text(encoding="utf-8")
    assert "first_eight=abcd1234" in text
    assert "eyJhbGciOiJIUzI1NiJ9" not in text and "<redacted>" in text
    assert "not auth" not in text


def test_auth_log_sink_can_be_disabled(monkeypatch, tmp_path):
    from lightfall.auth import log_sink

    log_sink.remove_auth_log_sink()
    monkeypatch.setenv("LIGHTFALL_AUTH_LOG", "0")
    assert log_sink.add_auth_log_sink(tmp_path / "a.log") is None
