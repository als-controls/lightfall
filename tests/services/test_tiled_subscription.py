"""start_subscription: tiled's start_in_thread, but it returns or raises.

tiled's ``Subscription.start_in_thread()`` waits on ``_connected_event`` with
no timeout; when the WebSocket handshake is rejected (401/500 raise an error
that tiled neither retries nor catches) its thread dies and the caller hangs
forever (issue #80).
"""

from __future__ import annotations

import threading
import time

import pytest

from lightfall.services.tiled_subscription import (
    SubscriptionStartError,
    start_subscription,
)


class _TiledLikeSub:
    """Mimics tiled's Subscription threading: start_in_thread waits forever."""

    def __init__(self, run):
        self._run_body = run
        self._connected_event = threading.Event()
        self._thread = None
        self.disconnect_calls = 0
        self.start_kwargs = None

    def start_in_thread(self, **kwargs):
        self.start_kwargs = kwargs
        self._thread = threading.Thread(target=self._run_body, args=(self,), daemon=True)
        self._thread.start()
        self._connected_event.wait()
        return self

    def disconnect(self):
        self.disconnect_calls += 1


def _connects(sub):
    sub._connected_event.set()
    time.sleep(0.5)  # keep receiving for a while


def _handshake_rejected(sub):
    raise RuntimeError("server rejected WebSocket connection: HTTP 401")


def _never_connects(sub):
    time.sleep(5)


def test_returns_the_subscription_once_connected():
    sub = _TiledLikeSub(_connects)
    assert start_subscription(sub, timeout=5, start=1, max_size=10) is sub
    assert sub.start_kwargs == {"start": 1, "max_size": 10}
    assert sub.disconnect_calls == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_raises_quickly_when_the_subscription_thread_dies_before_connecting():
    sub = _TiledLikeSub(_handshake_rejected)
    t0 = time.monotonic()
    with pytest.raises(SubscriptionStartError, match="exited before connecting"):
        start_subscription(sub, timeout=10)
    assert time.monotonic() - t0 < 2
    assert sub.disconnect_calls == 1


def test_raises_after_timeout_when_never_connected():
    sub = _TiledLikeSub(_never_connects)
    t0 = time.monotonic()
    with pytest.raises(SubscriptionStartError, match="within 0.3"):
        start_subscription(sub, timeout=0.3)
    assert 0.3 <= time.monotonic() - t0 < 2
    assert sub.disconnect_calls == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_releases_the_blocked_start_in_thread_call():
    sub = _TiledLikeSub(_handshake_rejected)
    before = {t.ident for t in threading.enumerate()}
    with pytest.raises(SubscriptionStartError):
        start_subscription(sub, timeout=5)
    time.sleep(0.2)
    leaked = [
        t
        for t in threading.enumerate()
        if t.ident not in before and t.name.startswith("tiled-subscription-start")
    ]
    assert leaked == []


def test_reraises_an_error_from_start_in_thread_itself():
    class _Refuses:
        def start_in_thread(self, **kwargs):
            raise RuntimeError("Cannot be restarted once stopped.")

        def disconnect(self):
            pass

    with pytest.raises(RuntimeError, match="Cannot be restarted"):
        start_subscription(_Refuses(), timeout=5)


def test_subscription_without_tiled_internals_still_works():
    class _Plain:
        def start_in_thread(self, **kwargs):
            return self

    sub = _Plain()
    assert start_subscription(sub, timeout=1) is sub


def test_real_tiled_subscription_with_rejected_handshake(monkeypatch):
    """Against tiled's own Subscription class: a non-retried connect error.

    tiled<0.2.24 hangs in start_in_thread, so start_subscription raises
    SubscriptionStartError when the thread dies; tiled>=0.2.24 re-raises the
    connect error itself, which start_subscription passes through. Either
    way the call must fail fast instead of hanging.
    """
    stream = pytest.importorskip("tiled.client.stream")

    class _Ctx:
        api_uri = stream.httpx.URL("http://tiled.invalid/api/v1/")
        http_client = object()

        def revoke_api_key(self, first_eight):
            pass

    class _RejectingWebsocket:
        def connect(self, *args, **kwargs):
            raise ValueError("server rejected WebSocket connection: HTTP 401")

        def close(self):
            pass

    monkeypatch.setattr(stream, "_auth_header", lambda context: ({}, None))
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    sub = stream.ContainerSubscription(_Ctx())
    sub._websocket = _RejectingWebsocket()

    t0 = time.monotonic()
    with pytest.raises((SubscriptionStartError, ValueError)):
        start_subscription(sub, timeout=10)
    assert time.monotonic() - t0 < 2
