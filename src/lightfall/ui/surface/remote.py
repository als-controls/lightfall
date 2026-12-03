"""The UI surface over IPC, for external agents (through lightfall-mcp-bridge).

Four trusted actions, registered only while the per-user preference
``remote.allow_ui_control`` is On (Off by default):

    ui.snapshot    {scope?, max_lines?}            -> {text}
    ui.act         {action, ref? | role/name/within, value?} -> {result}
    ui.wait        {condition, timeout_s?, ...}    -> {result}
    ui.screenshot  {scope?}                        -> {png_b64}

Trusted actions are reachable only through a session channel, so the bridge's existing
trust handshake applies, and the routed payload carries the caller's identity
(``data["_identity"]["app_name"]``); every act is logged with it.

While an external agent acts (and for ``ACTIVE_S`` after) the main window shows a banner
with Abort. Abort refuses further acts for ``ABORT_HOLD_S`` or until the setting is
toggled. Real input from the user refuses acts for ``USER_QUIET_S`` after it (the
phase-3 rule that a person at the window wins), and a live story's pause applies too.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

from lightfall.ui.surface import act as surface_act
from lightfall.ui.surface.tree import HIDDEN_PROPERTY, SurfaceError
from lightfall.utils.logging import logger

PREF_KEY = "remote.allow_ui_control"
ACTIONS = ("ui.snapshot", "ui.act", "ui.wait", "ui.screenshot")
ACTIVE_S = 10.0
ABORT_HOLD_S = 60.0
USER_QUIET_S = 5.0
BANNER_TEXT = "External agent operating this window"
_INPUT = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
          QEvent.Type.KeyPress, QEvent.Type.Wheel}


def _main_window() -> QWidget | None:
    from PySide6.QtWidgets import QMainWindow

    app = QApplication.instance()
    if app is None:
        return None
    wins = [w for w in app.topLevelWidgets() if isinstance(w, QMainWindow) and w.isVisible()]
    return wins[0] if wins else None


class ExternalBanner(QFrame):
    """The banner shown over the main window while an external agent acts."""

    def __init__(self, window: QWidget, on_abort) -> None:
        super().__init__(window)
        self.setProperty(HIDDEN_PROPERTY, True)
        self.setObjectName("externalAgentBanner")
        self.setStyleSheet("#externalAgentBanner { background: #b5452b; } QLabel { color: white; }")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 8, 4)
        self.label = QLabel(BANNER_TEXT)
        lay.addWidget(self.label, 1)
        self.abort_button = QPushButton("Abort")
        self.abort_button.setAccessibleName("Abort external agent")
        self.abort_button.setMinimumHeight(28)
        self.abort_button.clicked.connect(on_abort)
        lay.addWidget(self.abort_button)

    def place(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(0, 0, parent.width(), self.sizeHint().height())
            self.raise_()


class RemoteSurface(QObject):
    """Registers the ``ui.*`` actions on *ipc* while the preference is On."""

    #: Emitted (GUI thread) when the banner should show (True) or hide (False).
    activity = Signal(bool)

    def __init__(self, ipc: Any, prefs: Any = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ipc = ipc
        self._prefs = prefs
        self._handles: dict[str, Any] = {}
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="remote-ui")
        self._aborted_until = 0.0
        self._last_user_input = 0.0
        self._banner: ExternalBanner | None = None
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._hide_banner)
        self.activity.connect(self._on_activity, Qt.ConnectionType.QueuedConnection)
        self._input_filter_installed = False

    # --- the preference ---------------------------------------------------------------
    def start(self) -> None:
        prefs = self._prefs
        if prefs is None:
            from lightfall.ui.preferences.manager import PreferencesManager

            prefs = self._prefs = PreferencesManager.get_instance()
        prefs.subscribe(PREF_KEY, self._on_pref)
        self._on_pref(prefs.get(PREF_KEY, False))

    def stop(self) -> None:
        if self._prefs is not None:
            try:
                self._prefs.unsubscribe(PREF_KEY, self._on_pref)
            except Exception:  # noqa: BLE001
                pass
        self._set_enabled(False)
        self._executor.shutdown(wait=False, cancel_futures=True)

    @property
    def enabled(self) -> bool:
        return bool(self._handles)

    def _on_pref(self, value: Any) -> None:
        on = value is True or str(value).lower() in ("true", "1", "on", "yes")
        if on != self.enabled:
            self._aborted_until = 0.0  # toggling the setting clears an Abort
        self._set_enabled(on)

    def _set_enabled(self, on: bool) -> None:
        if on and not self._handles:
            for suffix, handler, description in [
                ("ui.snapshot", self._snapshot, "Outline of Lightfall's windows (roles, names, refs)"),
                ("ui.act", self._act, "Operate a widget with real input (click, fill, select, ...)"),
                ("ui.wait", self._wait, "Wait for idle, an element, a toast or a finished run"),
                ("ui.screenshot", self._screenshot, "PNG of the main window or a panel (base64)"),
            ]:
                self._handles[suffix] = self._ipc.register_action(
                    suffix, self._dispatcher(suffix, handler), description=description,
                    main_thread=False, trusted=True)
            self._install_input_filter()
            logger.info("remote UI control enabled ({})", ", ".join(ACTIONS))
        elif not on and self._handles:
            for handle in self._handles.values():
                try:
                    handle.unregister()
                except Exception:  # noqa: BLE001
                    logger.debug("remote UI: unregister failed", exc_info=True)
            self._handles.clear()
            self.activity.emit(False)
            logger.info("remote UI control disabled")

    # --- dispatch ---------------------------------------------------------------------
    def _dispatcher(self, suffix: str, fn):
        from lightfall.remote.protocol import error_reply, ok_reply

        def handle(subject: str, data: dict, reply: str | None) -> None:
            def run() -> None:
                try:
                    out = fn(data or {})
                    self._ipc.reply(reply, ok_reply(**out))
                except _Refused as e:
                    self._ipc.reply(reply, error_reply("denied", str(e)))
                except (SurfaceError, RuntimeError, ValueError) as e:
                    message = str(e).split("\n", 1)[0]
                    self._ipc.reply(reply, error_reply("bad_request", message))
                except Exception as e:  # noqa: BLE001 - never leave the caller hanging
                    logger.exception("remote UI: '{}' failed", suffix)
                    self._ipc.reply(reply, error_reply("unknown", str(e)))

            self._executor.submit(run)

        return handle

    @staticmethod
    def caller(data: dict) -> str:
        ident = data.get("_identity") or {}
        return str(ident.get("app_name") or "unknown")

    # --- handlers (worker threads) ----------------------------------------------------
    def _snapshot(self, data: dict) -> dict:
        from lightfall.claude._internal.threading import run_on_main_thread
        from lightfall.ui.surface.snapshot import snapshot

        text = run_on_main_thread(snapshot, data.get("scope") or None,
                                  int(data.get("max_lines") or 400))
        return {"text": text}

    def refusal(self) -> str | None:
        """Why an act would be refused now, or None."""
        now = time.monotonic()
        if now < self._aborted_until:
            return ("Aborted by the user at the window; acting is refused for "
                    f"{int(self._aborted_until - now)} s more (or until the setting is "
                    "toggled).")
        if now - self._last_user_input < USER_QUIET_S:
            return "Paused: the user is using the window. Nothing was done; try again shortly."
        reason = surface_act.paused()
        if reason:
            return f"Paused: {reason}. Nothing was done; try again shortly."
        return None

    def _act(self, data: dict) -> dict:
        from lightfall.ui.surface.tools import _target

        action = str(data.get("action") or "")
        target, value = _target(data), data.get("value")
        who = self.caller(data)
        why = self.refusal()
        if why:
            logger.info("remote ui.act by {} refused: {}", who, why)
            raise _Refused(why)
        logger.info("remote ui.act by {}: {} {} {}", who, action, target,
                    "" if value is None else repr(value))
        self.activity.emit(True)
        try:
            result = surface_act.act(action, target, value)
        finally:
            self.activity.emit(True)  # restart the 10 s window from the act's end
        return {"result": result}

    def _wait(self, data: dict) -> dict:
        from lightfall.ui.surface.wait import wait

        kw = {k: data[k] for k in ("role", "name", "within", "gone", "text", "kind") if k in data}
        result = wait(str(data.get("condition") or ""), float(data.get("timeout_s") or 30), **kw)
        return {"result": result}

    def _screenshot(self, data: dict) -> dict:
        from lightfall.claude._internal.threading import run_on_main_thread
        from lightfall.claude.tools.screenshot import capture_screenshot_b64
        from lightfall.ui.surface.tools import widget_for_scope

        scope = data.get("scope")

        def grab() -> str | None:
            w = widget_for_scope(scope) if scope else _main_window()
            if w is None:
                raise SurfaceError("no Lightfall window to capture")
            return capture_screenshot_b64(w.window() if not scope else w)

        png = run_on_main_thread(grab)
        if not png:
            raise SurfaceError("the capture was empty")
        return {"png_b64": png, "format": "png"}

    # --- banner, Abort and the user's input (GUI thread) ------------------------------
    def _on_activity(self, active: bool) -> None:
        if not active:
            self._hide_banner()
            return
        if self._banner is None:
            window = _main_window()
            if window is None:
                return
            self._banner = ExternalBanner(window, self.abort)
        self._banner.place()
        self._banner.show()
        self._hide_timer.start(int(ACTIVE_S * 1000))

    def _hide_banner(self) -> None:
        self._hide_timer.stop()
        if self._banner is not None:
            self._banner.hide()

    @property
    def banner_visible(self) -> bool:
        return self._banner is not None and self._banner.isVisible()

    def abort(self) -> None:
        self._aborted_until = time.monotonic() + ABORT_HOLD_S
        logger.info("remote UI control aborted by the user for {} s", int(ABORT_HOLD_S))
        self._hide_banner()

    def _install_input_filter(self) -> None:
        app = QApplication.instance()
        if app is not None and not self._input_filter_installed:
            app.installEventFilter(self)
            self._input_filter_installed = True

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if (event.type() in _INPUT and event.spontaneous() and not surface_act.acting()
                and self.banner_visible and not self._on_banner(obj)):
            self._last_user_input = time.monotonic()
        return False  # never swallow the user's input

    def _on_banner(self, obj: Any) -> bool:
        w = obj if isinstance(obj, QWidget) else None
        while w is not None:
            if w is self._banner:
                return True
            w = w.parentWidget()
        return False


class _Refused(SurfaceError):
    pass
