"""Ask CSM which Tiled server this console should use (per-branch Tiled).

Each beamline branch gets its own Tiled server on its endstation's hypervisor,
recorded in CSM (CSM docs/features/service-instances.md). At login, after the
CSM key is minted and before the Tiled key is, the session asks CSM

    GET <csm>/api/discovery/services?bind=<site.bind>

and this module remembers the answer for the rest of the session, so the Tiled
key, :func:`~lightfall.services.tiled_service.get_tiled_base_url` and the
TiledService connection all agree on one server.

WHICH WINS. CSM answers with the nearest instance and the scope that matched.
A branch, endstation or beamline instance wins over a configured ``tiled_url``:
CSM is the record of where that beamline's data lives. CSM's facility-wide
fallback does NOT override a configured ``tiled_url``: a beamline that points
somewhere on purpose keeps doing so (:func:`choose_url`). An unbound console
(``site.bind`` is "facility") does not ask.

Nothing here raises: a CSM that is unreachable, too old to know the route, or
answers with no Tiled service leaves the configured URL in place.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from lightfall.utils.logging import logger

#: The scope label CSM uses for its facility-wide instance.
FACILITY_SCOPE = "facility"

#: Seconds to wait for CSM before carrying on with the configured URL.
DISCOVERY_TIMEOUT = 5.0


@dataclass(frozen=True)
class DiscoveredTiled:
    """The Tiled server CSM named for this console."""

    url: str
    #: The scope that matched: "branchline 7.0.1.1", "beamline 7.0.1", "facility".
    scope: str

    @property
    def is_facility_wide(self) -> bool:
        """True when this is CSM's facility-wide fallback rather than a nearer instance."""
        return self.scope == FACILITY_SCOPE


_lock = threading.Lock()
_active: str | None = None


def discover(
    csm_base: str, api_key: str, bind: str, *, timeout: float = DISCOVERY_TIMEOUT
) -> DiscoveredTiled | None:
    """Ask one CSM which Tiled server serves ``bind``.

    Args:
        csm_base: CSM's base URL, no trailing slash.
        api_key: A CSM API key (minted at this login).
        bind: The console's ``site.bind``, e.g. ``branch:7.0.1.1``.
        timeout: Seconds to wait.

    Returns:
        The server, or None when CSM names none or cannot be asked.
    """
    url = f"{csm_base.rstrip('/')}/api/discovery/services?bind={quote(bind, safe=':')}"
    proxy: str | None = None
    try:
        from lightfall.ui.preferences.proxy_settings import ProxySettingsProvider

        proxy = ProxySettingsProvider.should_use_proxy_for_url(url)
    except Exception:
        proxy = None
    kwargs: dict = {"headers": {"Authorization": f"Apikey {api_key}"}, "timeout": timeout}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        response = httpx.get(url, **kwargs)
    except Exception as e:
        logger.warning("Tiled discovery: CSM {} unreachable: {}", csm_base, e)
        return None
    if response.status_code == 404:
        logger.info("Tiled discovery: CSM {} has no discovery route; using configured URL", csm_base)
        return None
    if response.status_code >= 400:
        logger.warning(
            "Tiled discovery: CSM {} answered {}: {}",
            csm_base,
            response.status_code,
            (response.text or "")[:300],
        )
        return None
    try:
        tiled = (response.json().get("services") or {}).get("tiled")
        if not tiled or not tiled.get("url"):
            logger.info("Tiled discovery: CSM names no Tiled server for {}", bind)
            return None
        return DiscoveredTiled(url=str(tiled["url"]).rstrip("/"), scope=str(tiled.get("scope", "")))
    except Exception as e:
        logger.warning("Tiled discovery: unreadable answer from CSM {}: {}", csm_base, e)
        return None


def choose_url(configured: str | None, found: DiscoveredTiled | None) -> str | None:
    """The Tiled URL this session should use instead of the configured one, if any.

    Args:
        configured: The ``tiled_url`` preference (may be empty).
        found: What CSM named, or None.

    Returns:
        The discovered URL when it should win, else None (keep the configured URL).
    """
    if found is None:
        return None
    if found.is_facility_wide and configured:
        return None
    return found.url


def set_active_url(url: str | None) -> None:
    """Remember (or forget, with None) the discovered Tiled URL for this session.

    Args:
        url: The server root, no ``/api/v1``.
    """
    global _active
    with _lock:
        _active = url.rstrip("/") if url else None


def active_url() -> str | None:
    """The discovered Tiled URL in force for this session, or None."""
    with _lock:
        return _active
