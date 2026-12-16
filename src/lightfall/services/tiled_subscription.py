"""Start a tiled WebSocket subscription without risking a hang.

tiled's ``Subscription.start_in_thread()`` starts the subscription thread and
then waits on an event that is only set once a connection succeeds, with no
timeout. When the handshake is rejected (an expired key's 401, a 500 from a
node that can't stream), tiled raises an error it neither retries nor catches,
the subscription thread dies, and the caller waits forever. When the error is
one it does retry, it keeps reconnecting, and the caller waits just as long.
Callers on the GUI thread freeze the UI (issue #80). tiled 0.2.24 fixed the
first case upstream (start_in_thread now re-raises the thread's error, and
:func:`start_subscription` passes it through); the retried case still waits
indefinitely.

:func:`start_subscription` makes ``start_in_thread`` return or raise. It runs
the call on a helper thread and waits until it returns, the subscription's own
thread dies without connecting, or ``timeout`` passes. On failure it
disconnects the subscription, releases the helper thread and raises
:class:`SubscriptionStartError`.

The early-death check and the release use tiled's private ``_thread`` and
``_connected_event`` attributes when they exist (tiled 0.2.x). Without them,
only the timeout applies.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from loguru import logger

#: Seconds to wait for the WebSocket handshake. A normal connect takes well
#: under a second, even through the SOCKS tunnel; this bounds how long a
#: GUI-thread caller can freeze when the server never accepts.
DEFAULT_CONNECT_TIMEOUT = 10.0

_POLL_INTERVAL = 0.05


class SubscriptionStartError(RuntimeError):
    """The subscription did not connect; it has been disconnected."""


def start_subscription(sub: Any, *, timeout: float = DEFAULT_CONNECT_TIMEOUT, **kwargs: Any) -> Any:
    """Call ``sub.start_in_thread(**kwargs)``, but return or raise.

    Args:
        sub: A tiled subscription (anything with ``start_in_thread``).
        timeout: Seconds to wait for the connection.
        **kwargs: Passed to ``start_in_thread`` (e.g. ``start``, ``max_size``).

    Returns:
        Whatever ``start_in_thread`` returned (tiled returns ``sub``).

    Raises:
        SubscriptionStartError: The subscription's thread exited before
            connecting, or no connection was made within ``timeout``.
        Exception: Whatever ``start_in_thread`` itself raised.
    """
    outcome: dict[str, Any] = {}

    def _start() -> None:
        try:
            outcome["result"] = sub.start_in_thread(**kwargs)
        except BaseException as exc:  # handed back to the caller below
            outcome["error"] = exc

    starter = threading.Thread(target=_start, daemon=True, name=f"tiled-subscription-start-{sub!r}")
    starter.start()

    deadline = time.monotonic() + timeout
    failure: str | None = None
    while True:
        starter.join(_POLL_INTERVAL)
        if not starter.is_alive():
            break
        if _died_before_connecting(sub):
            failure = "the subscription thread exited before connecting"
            break
        if time.monotonic() >= deadline:
            failure = f"no connection within {timeout:g} s"
            break

    if failure is None:
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("result")

    _abandon(sub, starter)
    logger.debug("tiled subscription {!r} not started: {}", sub, failure)
    raise SubscriptionStartError(f"tiled subscription {sub!r} did not start: {failure}")


def _died_before_connecting(sub: Any) -> bool:
    """True when tiled's subscription thread is gone and never connected."""
    worker = getattr(sub, "_thread", None)
    if worker is None or worker.is_alive():
        return False
    connected = getattr(sub, "_connected_event", None)
    # Connected and then ended (e.g. the stream closed at once): not a failure;
    # start_in_thread is about to return.
    return not (connected is not None and connected.is_set())


def _abandon(sub: Any, starter: threading.Thread) -> None:
    """Disconnect ``sub`` and free the helper thread stuck in start_in_thread."""
    try:
        sub.disconnect()
    except Exception as exc:
        logger.debug("disconnecting a failed tiled subscription: {}", exc)
    connected = getattr(sub, "_connected_event", None)
    if connected is not None:
        # The disconnect is already set, so tiled won't reconnect; this only
        # wakes the helper thread's wait so it can exit.
        connected.set()
        starter.join(1.0)
