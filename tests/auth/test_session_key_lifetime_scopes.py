"""The login mint must request the *scoped* key lifetime, not a stale local value.

Regression for 2026-12-03: application.yaml held tiled_session_key_lifetime=3600
(from before preferences became scope-aware), the user's scoped value was 604800,
and Preferences showed 604800. attach_session mints before scopes activate (it
must: the scope fetch authenticates with the logbook key minted there), so the
plain pre-scope read returned 3600 and every service key expired after an hour.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from lightfall.auth.service_key import MintedKey
from lightfall.auth.session import Session, SessionManager, User

KEY = "tiled_session_key_lifetime"
IDENTITY = "ronald"
USER_SCOPE = "user:7b98c28c-0000-0000-0000-000000000000"


@pytest.fixture(autouse=True)
def _isolation(monkeypatch):
    SessionManager.reset()
    # tests/conftest.py disables scopes suite-wide; these tests are about scope resolution.
    monkeypatch.delenv("LIGHTFALL_SCOPES_DISABLED", raising=False)
    monkeypatch.setattr("lightfall.devices.backend_types.csm.csm_mint_targets", lambda: [])
    monkeypatch.setattr("lightfall.services.tiled_service.get_tiled_base_url",
                        lambda: "https://tiled.test")
    monkeypatch.setattr("lightfall.logbook.url.get_logbook_base_url",
                        lambda: "https://logbook.test")
    from lightfall.settings import user_settings_client as usc_mod

    fake = MagicMock()
    fake.get_all.return_value = {}
    monkeypatch.setattr(usc_mod.UserSettingsClient, "get_instance", classmethod(lambda cls: fake))
    yield
    SessionManager.reset()


@pytest.fixture
def config_manager():
    cm = MagicMock()
    cm._store = {}
    cm.get.side_effect = lambda key, default=None: cm._store.get(key, default)
    cm.set.side_effect = lambda key, value, persist=True: cm._store.__setitem__(key, value)
    return cm


@pytest.fixture
def prefs(qapp, config_manager, monkeypatch):
    from lightfall.ui.preferences.manager import PreferencesManager

    PreferencesManager.reset()
    mgr = PreferencesManager(config_manager=config_manager)
    monkeypatch.setattr(PreferencesManager, "get_instance", classmethod(lambda cls: mgr))
    yield mgr
    PreferencesManager.reset()


@pytest.fixture
def scope_cache(tmp_path, monkeypatch):
    """Point the scope cache at tmp_path, bound to "facility"; returns a writer."""
    from lightfall.scopes.cache import SnapshotCache
    from lightfall.scopes.client import ChainInfo, Snapshot

    monkeypatch.setattr("lightfall.scopes.site.default_cache_dir", lambda: tmp_path)
    monkeypatch.setattr("lightfall.scopes.site.get_site_bind", lambda: "facility")
    cache = SnapshotCache(tmp_path)

    def write(user_settings: dict) -> None:
        chain = ChainInfo(chain=("facility", USER_SCOPE), roles={"facility": None, USER_SCOPE: "owner"},
                          entitled=(), facility_label="ALS")
        cache.save_chain("facility", chain, IDENTITY)
        cache.save_snapshot(Snapshot(scope="facility", settings={}, versions={}))
        cache.save_snapshot(Snapshot(scope=USER_SCOPE, settings=user_settings,
                                     versions=dict.fromkeys(user_settings, 1)))

    return write


def _capture_mints(monkeypatch) -> list[int]:
    requested: list[int] = []

    def fake_mint(url, bearer, *, expires_in, scopes, note, timeout=10.0):
        requested.append(expires_in)
        return MintedKey(secret="s" * 40, first_eight="ssssssss",
                         expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
                         scopes=tuple(scopes), note=note)

    monkeypatch.setattr("lightfall.auth.session.mint_service_key", fake_mint)
    return requested


def _login() -> SessionManager:
    sm = SessionManager.get_instance()
    sm.attach_session(Session(user=User(username=IDENTITY, attributes={"sub": "kc"}),
                              token="bearer", refresh_token="r", id_token="i"))
    return sm


def test_login_mint_requests_scoped_lifetime_over_stale_local(prefs, config_manager,
                                                              scope_cache, monkeypatch):
    config_manager._store[f"preferences.{KEY}"] = 3600     # stale local yaml value
    scope_cache({KEY: 604800})                              # what Preferences shows
    requested = _capture_mints(monkeypatch)

    # The bug's precondition: before scopes activate, the plain read sees the local value.
    assert prefs.get(KEY) == 3600

    _login()

    assert requested == [604800, 604800]  # tiled + logbook, both scoped


def test_local_disagreement_is_logged_and_local_value_kept(prefs, config_manager,
                                                           scope_cache, monkeypatch):
    from loguru import logger

    config_manager._store[f"preferences.{KEY}"] = 3600
    scope_cache({KEY: 604800})
    _capture_mints(monkeypatch)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        _login()
    finally:
        logger.remove(sink)

    assert any("local config has 3600" in line and "604800" in line for line in lines)
    assert config_manager._store[f"preferences.{KEY}"] == 3600  # not deleted


def test_no_scope_cache_falls_back_to_local(prefs, config_manager, scope_cache, monkeypatch):
    config_manager._store[f"preferences.{KEY}"] = 86400  # first login on this machine
    requested = _capture_mints(monkeypatch)
    _login()
    assert requested == [86400, 86400]


def test_unset_everywhere_uses_spec_default(prefs, scope_cache, monkeypatch):
    requested = _capture_mints(monkeypatch)
    _login()
    assert requested == [604800, 604800]


def test_corrupt_scope_cache_does_not_break_login(prefs, config_manager, tmp_path,
                                                 scope_cache, monkeypatch):
    config_manager._store[f"preferences.{KEY}"] = 3600
    (tmp_path / f"chain-{IDENTITY}_facility.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr("lightfall.ui.preferences.manager._cached_scope_value",
                        MagicMock(side_effect=ValueError("corrupt")))
    requested = _capture_mints(monkeypatch)
    _login()
    assert requested == [3600, 3600]


def test_get_for_user_prefers_active_backend_serving_user(prefs, scope_cache):
    scope_cache({KEY: 604800})
    active = MagicMock()
    active.bind = "facility"
    active.serves.side_effect = lambda ident, bind: ident == IDENTITY
    active.owns.return_value = True
    active.get.return_value = 1234
    prefs._scoped = active

    assert prefs.get_for_user(KEY, IDENTITY) == (1234, "scoped")
    # A different user: not served by the active backend, resolved from their cache.
    assert prefs.get_for_user(KEY, "someone-else", 7)[1] in ("local", "scope-cache")


def test_get_for_user_reads_scope_cache_before_activation(prefs, config_manager, scope_cache):
    config_manager._store[f"preferences.{KEY}"] = 3600
    scope_cache({KEY: 604800})
    assert prefs._scoped is None
    assert prefs.get_for_user(KEY, IDENTITY) == (604800, "scope-cache")
    assert prefs.get_for_user(KEY, None) == (3600, "local")
