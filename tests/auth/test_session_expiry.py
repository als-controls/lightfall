"""Session expiry (issue #83): an expiry is not a logout.

The state becomes EXPIRED, the user is kept and nothing is torn down; the same
user logging in again resumes, a different user resets.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from lightfall.auth import engine_guard
from lightfall.auth.policy import Permission, Role
from lightfall.auth.service_key import MintedKey
from lightfall.auth.session import AuthState, Session, SessionManager, User


@pytest.fixture(autouse=True)
def _reset(qapp):
    SessionManager.reset()
    yield
    SessionManager.reset()


@pytest.fixture
def sm(monkeypatch):
    manager = SessionManager.get_instance()
    manager.revoked = []
    monkeypatch.setattr(
        "lightfall.auth.session.revoke_service_key",
        lambda url, **kw: manager.revoked.append(url),
    )
    return manager


def _session(username="alice", *, expires_in_s: float = 3600) -> Session:
    return Session(user=User(
        username=username,
        roles={Role.USER},
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in_s),
    ))


def _key(secret="abcdefgh" + "x" * 32) -> MintedKey:
    return MintedKey(secret=secret, first_eight=secret[:8],
                     expires_at=datetime.now(UTC) + timedelta(hours=1), scopes=(), note="t")


def _record(sm):
    seen = SimpleNamespace(states=[], users=[], resumed=[], expiring=[])
    sm.state_changed.connect(lambda new, old: seen.states.append((old.name, new.name)))
    sm.user_changed.connect(lambda u: seen.users.append(u.username))
    sm.session_resumed.connect(lambda u: seen.resumed.append(u.username))
    sm.session_expiring.connect(seen.expiring.append)
    return seen


def _expire(sm):
    sm.session.user.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    sm.check_session_expiry()


# --- expiry -----------------------------------------------------------------

def test_expiry_enters_expired_without_teardown(sm):
    sm.attach_session(_session())
    sm._service_keys["tiled"] = _key()
    sm._service_key_urls["tiled"] = "https://t/api/v1"
    seen = _record(sm)

    _expire(sm)

    assert sm.state is AuthState.EXPIRED
    assert seen.states == [("AUTHENTICATED", "EXPIRED")]
    assert seen.users == []                      # no logout announced
    assert sm.current_user.username == "alice"   # identity kept
    assert sm.is_expired and not sm.is_authenticated
    assert "tiled" in sm._service_keys and sm.revoked == []


def test_expired_session_is_refused_with_a_reason(sm):
    sm.attach_session(_session())
    assert sm.check_permission(Permission.SCAN_RUN)
    _expire(sm)

    assert not sm.check_permission(Permission.SCAN_RUN)
    assert sm.check_permission(Permission.DEVICE_VIEW)  # what a guest may do
    with pytest.raises(PermissionError, match="expired.*log in again"):
        sm.require_permission(Permission.SCAN_RUN)
    sm.require_permission(Permission.DEVICE_VIEW)
    assert "has expired" in engine_guard.authorize_submit("count", {})
    assert "expired" in engine_guard.agent_denial("DEVICE_CONTROL")
    # runs started while expired are still attributed to the user
    assert engine_guard.submitter_metadata() == {"submitted_by": "alice"}


def test_permission_check_notices_expiry_before_the_timer(sm, qapp):
    sm.attach_session(_session())
    sm.session.user.expires_at = datetime.now(UTC) - timedelta(seconds=1)

    assert not sm.check_permission(Permission.SCAN_RUN)
    assert sm.state is AuthState.AUTHENTICATED  # queued, never inside the check
    qapp.processEvents()
    assert sm.state is AuthState.EXPIRED


def test_expiring_is_announced_once(sm):
    sm.attach_session(_session(expires_in_s=3600))
    seen = _record(sm)
    sm.check_session_expiry()
    assert seen.expiring == []

    sm.session.user.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    sm.check_session_expiry()
    sm.check_session_expiry()
    assert len(seen.expiring) == 1
    assert sm.state is AuthState.AUTHENTICATED


def test_session_without_expiry_never_expires(sm):
    session = _session()
    session.user.expires_at = None
    sm.attach_session(session)
    sm.check_session_expiry(now=datetime.now(UTC) + timedelta(days=365))
    assert sm.state is AuthState.AUTHENTICATED


# --- logging in again -------------------------------------------------------

def test_same_user_relogin_resumes(sm):
    sm.attach_session(_session())
    sm._service_keys["tiled"] = _key()
    sm._service_key_urls["tiled"] = "https://t/api/v1"
    _expire(sm)
    seen = _record(sm)

    sm.attach_session(_session())

    assert sm.state is AuthState.AUTHENTICATED
    assert seen.states == [("EXPIRED", "AUTHENTICATED")]  # never UNAUTHENTICATED
    assert seen.users == [] and seen.resumed == ["alice"]
    assert sm.revoked == [] and "tiled" in sm._service_keys
    assert sm.check_permission(Permission.SCAN_RUN)


def test_same_user_renewing_early_resumes(sm):
    sm.attach_session(_session())
    seen = _record(sm)
    sm.session.user.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    sm.check_session_expiry()
    assert len(seen.expiring) == 1

    sm.attach_session(_session(expires_in_s=7200))
    assert seen.states == [] and seen.users == [] and seen.resumed == ["alice"]

    # the renewed session gets its own warning
    sm.session.user.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    sm.check_session_expiry()
    assert len(seen.expiring) == 2


@pytest.mark.parametrize("expired", [True, False])
def test_different_user_login_resets(sm, monkeypatch, expired):
    purged = []
    fake_logbook = SimpleNamespace(_initialized=True, purge_synced=lambda: purged.append(1))
    monkeypatch.setattr(
        "lightfall.logbook.client.LogbookClient.get_instance", lambda: fake_logbook
    )
    sm.attach_session(_session())
    sm._service_keys["tiled"] = _key()
    sm._service_key_urls["tiled"] = "https://t/api/v1"
    if expired:
        _expire(sm)
    seen = _record(sm)
    replacing = []
    sm.state_changed.connect(lambda new, old: replacing.append(sm.replacing_session))

    sm.attach_session(_session("bob"))

    start = "EXPIRED" if expired else "AUTHENTICATED"
    assert seen.states == [(start, "UNAUTHENTICATED"), ("UNAUTHENTICATED", "AUTHENTICATED")]
    assert seen.users == ["anonymous", "bob"] and seen.resumed == []
    assert sm.revoked == ["https://t/api/v1"] and sm._service_keys == {}
    assert purged == [1]
    assert replacing == [True, True] and not sm.replacing_session
    assert sm.current_user.username == "bob"


def test_failed_relogin_stays_expired(sm):
    import asyncio

    class Provider:
        async def authenticate(self, **kw):
            return None

    sm.attach_session(_session())
    _expire(sm)
    sm.set_provider(Provider())
    seen = _record(sm)

    assert asyncio.run(sm.login("alice", "wrong")) is False
    assert sm.state is AuthState.EXPIRED and seen.states == []
    assert sm.current_user.username == "alice"


def test_logout_from_expired_is_a_full_logout(sm):
    import asyncio

    sm.attach_session(_session())
    _expire(sm)
    seen = _record(sm)
    asyncio.run(sm.logout())
    assert seen.states == [("EXPIRED", "UNAUTHENTICATED")]
    assert seen.users == ["anonymous"] and sm.session is None


# --- listeners --------------------------------------------------------------

def test_ipc_trust_survives_expiry_and_resume(sm):
    """core.application clears trust on UNAUTHENTICATED only; expiry never goes there."""
    seen = _record(sm)
    sm.attach_session(_session())
    _expire(sm)
    sm.attach_session(_session())
    assert all("UNAUTHENTICATED" not in pair[1] for pair in seen.states)


def test_github_credential_survives_expiry(sm):
    from lightfall.github.session import GitHubCredential, GitHubSession

    sm.attach_session(_session())
    gh = GitHubSession(auth_session=sm)
    gh.set_credential(GitHubCredential(
        token="github_pat_x", kind="pat", login="octo", expires_at=None,
        lightfall_user="alice",
    ))
    _expire(sm)
    assert gh.credential() is not None
    sm.attach_session(_session())
    assert gh.credential() is not None
    sm.attach_session(_session("bob"))
    assert gh.credential() is None


def test_tiled_keeps_its_connection_across_expiry(qapp):
    from lightfall.services.tiled_service import TiledAuthMode, TiledService

    calls = []
    svc = SimpleNamespace(
        _config=SimpleNamespace(auth_mode=TiledAuthMode.KEYCLOAK),
        is_connected=True,
        connect_async=lambda: calls.append("connect"),
        disconnect_tiled=lambda: calls.append("disconnect"),
    )
    handle = TiledService._on_auth_state_changed
    handle(svc, AuthState.EXPIRED, AuthState.AUTHENTICATED)
    handle(svc, AuthState.AUTHENTICATED, AuthState.EXPIRED)
    assert calls == []
    handle(svc, AuthState.EXPIRED, AuthState.AUTHENTICATED)
    handle(svc, AuthState.UNAUTHENTICATED, AuthState.EXPIRED)
    handle(svc, AuthState.AUTHENTICATED, AuthState.UNAUTHENTICATED)
    assert calls == ["disconnect", "connect"]


def test_status_bar_shows_expired_user(sm):
    from lightfall.ui.statusbar.plugins.user_status import UserStatusPlugin

    shown = {}
    plugin = UserStatusPlugin.__new__(UserStatusPlugin)
    plugin._session_manager = sm
    plugin.set_state = lambda text, **kw: shown.update(text=text, **kw)
    sm.attach_session(_session())
    _expire(sm)
    plugin.update()
    assert shown["text"] == "alice (session expired)"
    assert "expired" in shown["tooltip"].lower() and shown["role"] == "error"


# --- inactivity limit -------------------------------------------------------

def test_activity_restarts_the_limit(sm):
    sm.attach_session(_session(expires_in_s=3600))
    assert abs(sm.idle_limit.total_seconds() - 3600) < 5
    later = datetime.now(UTC) + timedelta(minutes=50)

    sm.note_activity(now=later)

    assert sm.session.user.expires_at == later + sm.idle_limit
    sm.check_session_expiry(now=later + timedelta(minutes=30))
    assert sm.state is AuthState.AUTHENTICATED
    sm.check_session_expiry(now=later + timedelta(minutes=61))
    assert sm.state is AuthState.EXPIRED


def test_activity_does_not_revive_a_lapsed_or_expired_session(sm):
    sm.attach_session(_session())
    sm.session.user.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    sm.note_activity()                      # ran out, timer has not noticed yet
    assert sm.is_expired
    sm.check_session_expiry()
    assert sm.state is AuthState.EXPIRED
    sm.note_activity()
    assert sm.is_expired and sm.state is AuthState.EXPIRED


def test_activity_rearms_the_warning(sm):
    sm.attach_session(_session(expires_in_s=3600))
    seen = _record(sm)
    t = datetime.now(UTC) + timedelta(minutes=50)
    sm.check_session_expiry(now=t)
    assert len(seen.expiring) == 1
    sm.note_activity(now=t)
    sm.check_session_expiry(now=t + timedelta(minutes=1))
    assert len(seen.expiring) == 1          # limit restarted: nothing to warn about
    sm.check_session_expiry(now=t + timedelta(minutes=50))
    assert len(seen.expiring) == 2


def test_short_limit_warns_late(sm):
    sm.attach_session(_session(expires_in_s=20 * 60))  # warning window: 5 min
    seen = _record(sm)
    sm.check_session_expiry(now=datetime.now(UTC) + timedelta(minutes=10))
    assert seen.expiring == []
    sm.check_session_expiry(now=datetime.now(UTC) + timedelta(minutes=16))
    assert len(seen.expiring) == 1


def test_activity_without_a_limit_is_ignored(sm):
    session = _session()
    session.user.expires_at = None
    sm.attach_session(session)
    sm.note_activity()
    assert sm.idle_limit is None and sm.session.user.expires_at is None


def test_watcher_reports_input_only_and_throttles(sm, qapp, monkeypatch):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QWidget

    from lightfall.auth.activity import ActivityWatcher

    calls = []
    monkeypatch.setattr(sm, "note_activity", lambda: calls.append(1))
    watcher = ActivityWatcher()
    qapp.installEventFilter(watcher)
    widget = QWidget()
    try:
        move = QMouseEvent(QEvent.Type.MouseMove, QPointF(1, 1), QPointF(1, 1),
                           Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                           Qt.KeyboardModifier.NoModifier)
        key = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier)
        qapp.sendEvent(widget, move)
        assert calls == []                  # movement is not activity
        qapp.sendEvent(widget, key)
        qapp.sendEvent(widget, key)
        assert calls == [1]                 # throttled
        watcher._last = float("-inf")
        qapp.sendEvent(widget, key)
        assert calls == [1, 1]
    finally:
        qapp.removeEventFilter(watcher)


# --- re-login ahead of service-key expiry -----------------------------------

def _key_expiring(hours: float) -> MintedKey:
    import dataclasses

    return dataclasses.replace(_key(), expires_at=datetime.now(UTC) + timedelta(hours=hours))


def _attach_with_key(sm, monkeypatch, key, session):
    session.token = "bearer"
    monkeypatch.setattr(
        sm, "_mint_all_service_keys", lambda token: sm._service_keys.update(tiled=key)
    )
    sm.attach_session(session)


def test_session_ends_ahead_of_the_earliest_key(sm, monkeypatch):
    key = _key_expiring(10)                      # margin: 10% = 1 h
    _attach_with_key(sm, monkeypatch, key, _session(expires_in_s=8 * 3600))
    deadline = sm.relogin_deadline
    assert abs((key.expires_at - deadline) - timedelta(hours=1)) < timedelta(seconds=5)
    assert sm.session.user.expires_at <= deadline   # 8 h limit is inside it

    # activity moves the limit, but never past the deadline
    sm.note_activity(now=datetime.now(UTC) + timedelta(hours=7))
    assert sm.session.user.expires_at == deadline
    sm.note_activity(now=datetime.now(UTC) + timedelta(hours=8))
    assert sm.session.user.expires_at == deadline
    sm.check_session_expiry(now=deadline + timedelta(seconds=1))
    assert sm.state is AuthState.EXPIRED
    assert not key.is_expired                       # still time to log in again


def test_short_lived_key_caps_a_longer_session(sm, monkeypatch):
    key = _key_expiring(1)                       # margin: 15 min floor
    _attach_with_key(sm, monkeypatch, key, _session(expires_in_s=2 * 3600))
    assert sm.session.user.expires_at == sm.relogin_deadline
    assert abs((key.expires_at - sm.relogin_deadline) - timedelta(minutes=15)) \
        < timedelta(seconds=5)
    assert abs(sm.idle_limit - timedelta(hours=2)) < timedelta(seconds=5)


def test_relogin_moves_the_deadline(sm, monkeypatch):
    _attach_with_key(sm, monkeypatch, _key_expiring(1), _session())
    first = sm.relogin_deadline
    _attach_with_key(sm, monkeypatch, _key_expiring(10), _session())
    assert sm.relogin_deadline > first
    assert sm.session.user.expires_at > first


def test_no_keys_no_deadline(sm):
    sm.attach_session(_session())
    assert sm.relogin_deadline is None


# --- "Continue as <name>" follows the session limit -------------------------

@pytest.fixture
def stash_file(tmp_path, monkeypatch):
    from lightfall.auth import sso_stash

    path = tmp_path / "keycloak-sso.json"
    monkeypatch.setattr(sso_stash, "stash_path", lambda: path)
    return path


def test_continue_as_is_withheld_after_the_session_runs_out(sm, stash_file, monkeypatch):
    import time

    from lightfall.auth.providers.keycloak import KeycloakAuthProvider
    from lightfall.auth.sso_stash import SsoStash, load_stash, save_stash

    save_stash(SsoStash("iss", "alice", "Alice", ["c=1"]))
    provider = KeycloakAuthProvider.__new__(KeycloakAuthProvider)
    provider._config = SimpleNamespace(issuer="iss")
    monkeypatch.setattr(provider, "_is_remote_display", lambda: False)
    monkeypatch.setattr("lightfall.auth.providers.keycloak.resume_enabled", lambda: True)
    assert provider.resumable_stash() is not None   # nothing recorded: offered

    sm.attach_session(_session(expires_in_s=3600))
    recorded = load_stash("iss").session_valid_until
    assert abs(recorded - (time.time() + 3600)) < 5
    assert provider.resumable_stash() is not None   # session live: offered

    # activity moves the recorded limit (at most once a minute)
    sm._limit_recorded_at = float("-inf")
    sm.note_activity(now=datetime.now(UTC) + timedelta(minutes=30))
    assert load_stash("iss").session_valid_until > recorded + 1700

    # the session ran out (also true after a restart: the time is in the file)
    stash = load_stash("iss")
    stash.session_valid_until = time.time() - 1
    save_stash(stash)
    assert provider.resumable_stash() is None
    assert load_stash("iss") is not None            # kept; a password login renews it


def test_session_limit_is_not_recorded_for_someone_else(sm, stash_file):
    from lightfall.auth.sso_stash import SsoStash, load_stash, save_stash

    save_stash(SsoStash("iss", "bob", "Bob", ["c=1"]))
    sm.attach_session(_session("alice"))
    assert load_stash("iss").session_valid_until is None
