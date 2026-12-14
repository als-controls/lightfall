"""Keep the live device catalog in line with the resolved ``device_backends`` rows.

At startup, ``device_backends`` can be read before server scopes have loaded.
The read falls back to this console's local layer, so backends defined at
branch or beamline scope would be missed for the whole session. The follower
re-applies the rows whenever they (or the global connection settings) change:
when the scoped store loads, when the scope chain switches, on logout or login
as another user, and on server-side edits. ``apply_backend_rows`` diffs by row,
so unchanged rows keep their live devices.
"""

from __future__ import annotations

import json
from typing import Any

from loguru import logger
from PySide6.QtCore import QObject, QTimer

from lightfall.devices.backend_types.rows import (
    DEVICE_BACKENDS_KEY,
    BackendRow,
    build_context,
    load_or_migrate,
)
from lightfall.devices.backend_types.startup import apply_backend_rows

#: Preference keys that feed the rows or their BuildContext.
WATCHED_KEYS = (
    DEVICE_BACKENDS_KEY,
    "device_instantiate_mode",
    "device_connection_timeout",
    "device_happi_instantiate",  # legacy fallback for device_instantiate_mode
)

_FOLLOWER: BackendRowsFollower | None = None


def _toast(title: str, text: str) -> None:
    try:
        from lightfall.ui.toast import ToastManager

        ToastManager.get_instance().warning(title, text)
    except Exception:  # noqa: BLE001 - no main window (tests, early startup)
        logger.warning("{}: {}", title, text)


class BackendRowsFollower(QObject):
    """Re-applies ``device_backends`` to the catalog when its resolved value changes.

    Changes are coalesced: a burst (e.g. the initial scope load emitting
    several keys) causes a single apply after ``debounce_ms``.
    """

    def __init__(
        self,
        prefs: Any,
        *,
        catalog: Any,
        initial_rows: list[BackendRow],
        debounce_ms: int = 200,
        notify: Any = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._prefs = prefs
        self._catalog = catalog
        self._notify = notify or _toast
        self._applied = self._fingerprint(initial_rows, build_context(prefs.get))
        self._restart_noted: str | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(debounce_ms)
        self._timer.timeout.connect(self.apply_now)
        for key in WATCHED_KEYS:
            prefs.subscribe(key, self._on_value)
        prefs.scopes_changed.connect(self._on_scopes)
        settled = getattr(prefs, "scopes_settled", None)
        if settled is not None:
            settled.connect(self.schedule)

    def stop(self) -> None:
        self._timer.stop()
        for key in WATCHED_KEYS:
            self._prefs.unsubscribe(key, self._on_value)
        for signal, slot in ((self._prefs.scopes_changed, self._on_scopes),
                             (getattr(self._prefs, "scopes_settled", None), self.schedule)):
            if signal is None:
                continue
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def _on_value(self, _value: Any) -> None:
        self.schedule()

    def _on_scopes(self, _info: Any) -> None:
        self.schedule()

    def schedule(self) -> None:
        self._timer.start()  # restarts a pending timer: one apply per burst

    @staticmethod
    def _fingerprint(rows: list[BackendRow], ctx: Any) -> str:
        return json.dumps([[r.to_dict() for r in rows], repr(ctx)], sort_keys=True, default=str)

    def apply_now(self) -> None:
        """Apply the currently-resolved rows (no-op if nothing changed since last time)."""
        self._timer.stop()
        prefs = self._prefs
        if getattr(prefs, "scopes_loading", False):
            return  # scopes_settled schedules another pass
        rows = load_or_migrate(prefs)
        ctx = build_context(prefs.get)
        fingerprint = self._fingerprint(rows, ctx)
        if fingerprint == self._applied:
            return
        if not apply_backend_rows(rows, ctx):
            if self._restart_noted != fingerprint:
                self._restart_noted = fingerprint
                logger.warning("Device backend rows changed; switching session mode takes a restart")
                self._notify(
                    "Restart needed",
                    "Device backend settings changed in a way that needs a Lightfall restart.",
                )
            return
        self._applied = fingerprint
        self._restart_noted = None
        names = [r.name for r in rows if r.enabled]
        if names:
            logger.info("Device backends updated from preferences: {}", ", ".join(names))
        elif not self._catalog.backends:
            logger.warning("No device backends enabled (Settings -> Devices)")


def follow_backend_rows(prefs: Any, *, catalog: Any, initial_rows: list[BackendRow],
                        **kwargs: Any) -> BackendRowsFollower:
    """Start (or replace) the session's follower."""
    global _FOLLOWER
    if _FOLLOWER is not None:
        _FOLLOWER.stop()
    _FOLLOWER = BackendRowsFollower(prefs, catalog=catalog, initial_rows=initial_rows, **kwargs)
    return _FOLLOWER
