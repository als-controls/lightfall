"""Feeds keyboard and mouse input in Lightfall to the session's inactivity limit.

``SessionManager`` treats the session limit as an inactivity limit; this is what
tells it the user is there. Only real input counts (key presses, mouse buttons,
the wheel, touch): mouse movement, running plans, agents and timers do not.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QCoreApplication, QEvent, QObject

from lightfall.auth.session import SessionManager

_INPUT = frozenset({
    QEvent.Type.KeyPress,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.Wheel,
    QEvent.Type.TouchBegin,
})


class ActivityWatcher(QObject):
    """Application event filter that reports input to ``SessionManager.note_activity``.

    Every event in the process passes through ``eventFilter``, so it does one set
    lookup and reports at most once per ``MIN_INTERVAL_S``.
    """

    MIN_INTERVAL_S = 5.0

    _instance: ActivityWatcher | None = None

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._last = float("-inf")

    @classmethod
    def install(cls) -> ActivityWatcher | None:
        """Install one watcher on the running application (GUI thread)."""
        app = QCoreApplication.instance()
        if app is None:
            return None
        if cls._instance is None:
            cls._instance = cls(app)
            app.installEventFilter(cls._instance)
        return cls._instance

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() in _INPUT:
            now = time.monotonic()
            if now - self._last >= self.MIN_INTERVAL_S:
                self._last = now
                SessionManager.get_instance().note_activity()
        return False
