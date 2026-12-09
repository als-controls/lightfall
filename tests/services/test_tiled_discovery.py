"""Tiled discovery: the session asks CSM which Tiled server this console uses.

Covers lightfall.services.tiled_discovery (the request, which answer wins,
the session state) and its place in SessionManager's login mint: CSM key
first, then discovery, then the Tiled key against the discovered server.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from lightfall.auth.service_key import MintedKey
from lightfall.auth.session import SessionManager
from lightfall.services import tiled_discovery
from lightfall.services.tiled_discovery import DiscoveredTiled, choose_url

CSM = "https://csm.test"


@pytest.fixture(autouse=True)
def _clean():
    """Fresh session manager and no discovered URL around every test."""
    SessionManager.reset()
    tiled_discovery.set_active_url(None)
    yield
    SessionManager.reset()
    tiled_discovery.set_active_url(None)


def _minted(secret: str) -> MintedKey:
    return MintedKey(
        secret=secret,
        first_eight=secret[:8].ljust(8, "x"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scopes=(),
        note="test",
    )


class _Resp:
    """A minimal stand-in for an httpx response."""

    def __init__(self, status: int, body: dict | None = None, text: str = ""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        return self._body


# --- choose_url -----------------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "found", "expected"),
    [
        (None, None, None),
        ("http://mine:8000", None, None),
        (None, DiscoveredTiled("http://bl:8000", "branchline 7.0.1.1"), "http://bl:8000"),
        ("http://mine:8000", DiscoveredTiled("http://bl:8000", "branchline 7.0.1.1"), "http://bl:8000"),
        ("http://mine:8000", DiscoveredTiled("http://bl:8000", "beamline 7.0.1"), "http://bl:8000"),
        # CSM's facility-wide fallback never overrides a configured URL...
        ("http://mine:8000", DiscoveredTiled("http://central:8000", "facility"), None),
        # ...but is used when nothing is configured.
        (None, DiscoveredTiled("http://central:8000", "facility"), "http://central:8000"),
        ("", DiscoveredTiled("http://central:8000", "facility"), "http://central:8000"),
    ],
)
def test_choose_url(configured, found, expected) -> None:
    """A scoped CSM instance wins; the facility-wide one only fills a gap."""
    assert choose_url(configured, found) == expected


# --- discover -------------------------------------------------------------


def test_discover_reads_the_tiled_service(monkeypatch) -> None:
    """The request carries the CSM key and the bind; the answer is parsed."""
    seen = {}

    def fake_get(url, headers, timeout, **kw):
        seen.update(url=url, headers=headers)
        return _Resp(
            200,
            {"bind": "branch:7.0.1.1", "services": {"tiled": {
                "url": "http://bl701tiled:8000/", "scope": "branchline 7.0.1.1",
                "status": "running", "software_version": "abc"}}},
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    found = tiled_discovery.discover(CSM, "csm-key", "branch:7.0.1.1")
    assert found == DiscoveredTiled("http://bl701tiled:8000", "branchline 7.0.1.1")
    assert seen["url"] == f"{CSM}/api/discovery/services?bind=branch:7.0.1.1"
    assert seen["headers"] == {"Authorization": "Apikey csm-key"}


@pytest.mark.parametrize(
    "response",
    [
        _Resp(404, text="Not Found"),  # a CSM without the route
        _Resp(401, text="no"),
        _Resp(200, {"bind": "x", "services": {}}),  # no Tiled anywhere
        _Resp(200, None),  # unreadable
    ],
)
def test_discover_returns_none_rather_than_raising(monkeypatch, response) -> None:
    """Every way CSM can fail to name a server is None, never an exception."""
    monkeypatch.setattr(httpx, "get", lambda *a, **k: response)
    assert tiled_discovery.discover(CSM, "k", "branch:7.0.1.1") is None


def test_discover_survives_an_unreachable_csm(monkeypatch) -> None:
    """A connection error is None."""

    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", boom)
    assert tiled_discovery.discover(CSM, "k", "branch:7.0.1.1") is None


# --- The login mint -------------------------------------------------------


@pytest.fixture
def login(monkeypatch):
    """Run the login mint with fakes; returns a function giving the tiled mint URL.

    The fakes: CSM target ``CSM``, a configurable ``site.bind``, ``tiled_url``
    preference and CSM answer, and a mint that records every URL it was called for.
    """
    state = {"bind": "branch:7.0.1.1", "pref": "", "answer": None, "minted": []}

    def fake_mint(url, bearer, *, expires_in, scopes, note, timeout=10.0):
        state["minted"].append(url)
        return _minted(f"key-for-{url}")

    monkeypatch.setattr("lightfall.auth.session.mint_service_key", fake_mint)
    monkeypatch.setattr("lightfall.devices.backend_types.csm.csm_mint_targets", lambda: [CSM])
    monkeypatch.setattr("lightfall.scopes.site.get_site_bind", lambda: state["bind"])
    monkeypatch.setattr(
        "lightfall.services.tiled_service._load_tiled_url_pref", lambda: state["pref"] or None
    )
    monkeypatch.setattr("lightfall.logbook.url.get_logbook_base_url", lambda: "https://logbook.test")
    monkeypatch.setattr(
        tiled_discovery,
        "discover",
        lambda base, key, bind, **kw: state.setdefault("asked", (base, key, bind)) and state["answer"],
    )

    def run():
        SessionManager.get_instance()._mint_all_service_keys("bearer")
        others = (f"{CSM}/api/v1", "https://logbook.test/api/v1")
        return next(u for u in state["minted"] if u not in others)

    return state, run


def test_csm_is_minted_before_tiled_and_its_key_asks(login) -> None:
    """The CSM key is minted first and is the one discovery presents."""
    state, run = login
    state["answer"] = DiscoveredTiled("http://bl701tiled:8000", "branchline 7.0.1.1")
    run()
    assert state["minted"][0] == f"{CSM}/api/v1"
    assert state["asked"] == (CSM, f"key-for-{CSM}/api/v1", "branch:7.0.1.1")


def test_tiled_key_is_minted_against_the_discovered_server(login) -> None:
    """A branch instance from CSM wins over the configured URL, for the mint and for the session."""
    state, run = login
    state["pref"] = "http://configured:8000"
    state["answer"] = DiscoveredTiled("http://bl701tiled:8000", "branchline 7.0.1.1")
    assert run() == "http://bl701tiled:8000/api/v1"
    assert tiled_discovery.active_url() == "http://bl701tiled:8000"
    from lightfall.services.tiled_service import get_tiled_base_url

    assert get_tiled_base_url() == "http://bl701tiled:8000"


def test_facility_fallback_keeps_a_configured_url(login) -> None:
    """CSM's facility-wide answer does not move a console that has its own tiled_url."""
    state, run = login
    state["pref"] = "http://configured:8000"
    state["answer"] = DiscoveredTiled("http://central:8000", "facility")
    assert run() == "http://configured:8000/api/v1"
    assert tiled_discovery.active_url() is None


def test_an_unbound_console_does_not_ask(login) -> None:
    """site.bind 'facility' means no discovery and the configured URL."""
    state, run = login
    state["bind"] = "facility"
    state["pref"] = "http://configured:8000"
    state["answer"] = DiscoveredTiled("http://bl701tiled:8000", "branchline 7.0.1.1")
    assert run() == "http://configured:8000/api/v1"
    assert "asked" not in state


def test_no_answer_falls_back_to_the_configured_url(login) -> None:
    """CSM naming nothing leaves the configured URL in place."""
    state, run = login
    state["pref"] = "http://configured:8000"
    state["answer"] = None
    assert run() == "http://configured:8000/api/v1"
    assert tiled_discovery.active_url() is None


def test_logout_forgets_the_discovered_url() -> None:
    """The next login asks CSM again."""
    import asyncio

    from lightfall.auth.session import Session, User

    sm = SessionManager.get_instance()
    sm._session = Session(user=User(username="tester"))
    tiled_discovery.set_active_url("http://bl701tiled:8000")
    asyncio.run(sm.logout())
    assert tiled_discovery.active_url() is None


# --- The TiledService connects where the key was minted -------------------


@pytest.fixture
def tiled_service():
    """A fresh TiledService with its connect thread and auth check stubbed."""
    from unittest.mock import MagicMock, patch

    from lightfall.auth.session import AuthState
    from lightfall.services.tiled_service import TiledService

    TiledService.reset()
    svc = TiledService.get_instance()
    session = MagicMock(state=AuthState.AUTHENTICATED)
    with (
        patch("lightfall.services.tiled_service.QThreadFuture") as qtf,
        patch("lightfall.auth.session.SessionManager.get_instance", return_value=session),
    ):
        svc._test_qtf = qtf
        yield svc
    svc._health_timer.stop()
    TiledService.reset()


def test_keycloak_connect_uses_the_discovered_server(tiled_service) -> None:
    """In Keycloak mode the service connects to the server CSM named, not its configured URL."""
    from lightfall.services.tiled_service import TiledAuthMode, TiledConfig

    tiled_service._config = TiledConfig(
        url="http://configured:8000", api_key=None, enabled=True, auth_mode=TiledAuthMode.KEYCLOAK
    )
    tiled_discovery.set_active_url("http://bl701tiled:8000")
    tiled_service.connect_async()
    assert tiled_service._test_qtf.call_args.args[2] == "http://bl701tiled:8000"
    assert tiled_service.config.url == "http://bl701tiled:8000"


def test_connect_keeps_its_url_without_discovery(tiled_service) -> None:
    """No discovered server: the configured URL is used unchanged."""
    from lightfall.services.tiled_service import TiledAuthMode, TiledConfig

    tiled_service._config = TiledConfig(
        url="http://configured:8000", api_key=None, enabled=True, auth_mode=TiledAuthMode.KEYCLOAK
    )
    tiled_service.connect_async()
    assert tiled_service._test_qtf.call_args.args[2] == "http://configured:8000"
