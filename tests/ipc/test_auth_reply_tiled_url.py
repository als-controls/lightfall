"""The Tiled URL in the approved ``auth.request`` reply.

An approved app receives this console's Tiled API key and the server it is
valid for. The URL comes from the same source as
``services.tiled_service.get_tiled_base_url``: the server CSM named for this
console at login wins over the ``tiled_url`` preference. With neither set the
reply carries an empty string, not the placeholder default. The key was minted
against that server at login; if the two disagree, the key's server is named.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from lightfall.auth.service_key import MintedKey
from lightfall.auth.session import SessionManager
from lightfall.core.application import LFApplication
from lightfall.ipc.service import IPCService
from lightfall.services import tiled_discovery
from lightfall.services.tiled_service import (
    DEFAULT_TILED_URL,
    configured_tiled_base_url,
    get_tiled_base_url,
)

DISCOVERED = "http://bl701tiled:8000"
PREF = "http://configured:8000"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """Fresh session manager, no discovered server, no tiled_url preference."""
    SessionManager.reset()
    tiled_discovery.set_active_url(None)
    state = {"pref": None}
    monkeypatch.setattr(
        "lightfall.services.tiled_service._load_tiled_url_pref", lambda: state["pref"]
    )
    yield state
    SessionManager.reset()
    tiled_discovery.set_active_url(None)


def _mint(sm: SessionManager, api_root: str, secret: str = "tiled-key") -> None:
    sm._service_keys["tiled"] = MintedKey(
        secret=secret,
        first_eight=secret[:8].ljust(8, "x"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scopes=(),
        note="test",
    )
    sm._service_key_urls["tiled"] = api_root


def _app() -> LFApplication:
    app = LFApplication.__new__(LFApplication)
    session = MagicMock()
    session.user.attributes = {"sub": "user-1"}
    app._get_current_session = lambda: session
    return app


def _reply_extra(app: LFApplication) -> dict:
    ipc = MagicMock(spec=IPCService)
    ipc.build_auth_response.return_value = {"status": "approved"}
    app._approved_auth_reply(ipc, "stxm-live")
    return ipc.build_auth_response.call_args.kwargs["extra"]


# --- which server the console uses ----------------------------------------


def test_assigned_server_wins_over_the_preference(_clean) -> None:
    _clean["pref"] = PREF
    tiled_discovery.set_active_url(DISCOVERED)
    assert _app()._get_tiled_url() == DISCOVERED
    assert configured_tiled_base_url() == DISCOVERED
    assert get_tiled_base_url() == DISCOVERED


def test_preference_is_used_when_no_server_is_assigned(_clean) -> None:
    _clean["pref"] = PREF
    assert _app()._get_tiled_url() == PREF
    assert configured_tiled_base_url() == PREF
    assert get_tiled_base_url() == PREF


def test_unset_console_names_no_server_while_the_app_falls_back_to_the_default(_clean) -> None:
    """The reply must not point a client at the placeholder default."""
    assert _app()._get_tiled_url() == ""
    assert configured_tiled_base_url() is None
    assert get_tiled_base_url() == DEFAULT_TILED_URL


def test_unreadable_preference_counts_as_unset(monkeypatch) -> None:
    def boom():
        raise RuntimeError("prefs not initialised")

    monkeypatch.setattr("lightfall.services.tiled_service._load_tiled_url_pref", boom)
    assert _app()._get_tiled_url() == ""
    assert configured_tiled_base_url() is None
    assert get_tiled_base_url() == DEFAULT_TILED_URL


# --- the reply: key and URL agree -----------------------------------------


def test_reply_names_the_assigned_server_the_key_was_minted_against(_clean) -> None:
    _clean["pref"] = PREF
    tiled_discovery.set_active_url(DISCOVERED)
    _mint(SessionManager.get_instance(), DISCOVERED + "/api/v1")

    extra = _reply_extra(_app())

    assert extra["tiled_url"] == DISCOVERED
    assert extra["tiled_token"] == "tiled-key"


def test_reply_names_the_preference_when_none_is_assigned(_clean) -> None:
    _clean["pref"] = PREF
    _mint(SessionManager.get_instance(), PREF + "/api/v1")

    extra = _reply_extra(_app())

    assert extra["tiled_url"] == PREF
    assert extra["tiled_token"] == "tiled-key"


def test_reply_is_empty_when_nothing_is_configured_and_no_key_was_minted(_clean) -> None:
    extra = _reply_extra(_app())

    assert extra["tiled_url"] == ""
    assert extra["tiled_token"] is None


def test_reply_names_the_keys_server_when_the_preference_changed_after_login(_clean) -> None:
    """A key sent with a URL it is not valid for would be refused there, and leaked."""
    _clean["pref"] = "http://moved:8000"
    _mint(SessionManager.get_instance(), PREF + "/api/v1")

    extra = _reply_extra(_app())

    assert extra["tiled_url"] == PREF
    assert extra["tiled_token"] == "tiled-key"


def test_reply_names_the_default_only_when_the_key_was_actually_minted_there(_clean) -> None:
    """Nothing configured, but login minted a key against the default server."""
    _mint(SessionManager.get_instance(), DEFAULT_TILED_URL + "/api/v1")

    extra = _reply_extra(_app())

    assert extra["tiled_url"] == DEFAULT_TILED_URL
    assert extra["tiled_token"] == "tiled-key"


def test_expired_key_is_not_sent_and_does_not_steer_the_url(_clean) -> None:
    _clean["pref"] = PREF
    sm = SessionManager.get_instance()
    _mint(sm, "http://old:8000/api/v1")
    sm._service_keys["tiled"] = MintedKey(
        secret="stale",
        first_eight="stalexxx",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
        scopes=(),
        note="test",
    )

    extra = _reply_extra(_app())

    assert extra["tiled_url"] == PREF
    assert extra["tiled_token"] is None
