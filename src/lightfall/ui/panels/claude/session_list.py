"""Past assistant sessions: a background-loaded list and a browser dialog.

Listing sessions reads every session file of the store, which takes seconds on some
machines, so nothing here does it on the GUI thread. ``SessionListCache`` keeps the
last result and refreshes it on a worker; ``SessionBrowserDialog`` searches that
list and previews a transcript (also loaded on a worker) before resuming it.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from lightfall.agents.backend import SessionInfo, SessionStore, TranscriptEntry
from lightfall.utils.logging import logger

#: Sessions kept in the cache (the stores read everything regardless of the limit).
CACHE_LIMIT = 200

Runner = Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None]
StoreFactory = Callable[[], tuple[Any, SessionStore]]


def thread_runner(fn: Callable[[], Any], ok: Callable[[Any], None],
                  err: Callable[[Exception], None]) -> None:
    """Run ``fn`` on a ``QThreadFuture``; ``ok``/``err`` come back on the GUI thread."""
    from lightfall.utils.threads import QThreadFuture

    QThreadFuture(fn, callback_slot=ok, except_slot=err, name="assistant-sessions",
                  log_exceptions=False).start()


def default_store() -> tuple[Any, SessionStore]:
    """``(key, store)`` for the main assistant's current backend and directory."""
    from lightfall.agents.backends.select import backend_kind, make_session_store
    from lightfall.claude.agent import lightfall_agent_cwd

    kind, cwd = backend_kind(), lightfall_agent_cwd()
    return (kind, cwd), make_session_store(kind, cwd)


def format_when(info: SessionInfo) -> str:
    """``2026-12-14 13:05`` for a session's last change, or '' when unknown."""
    if info.last_modified is None:
        return ""
    try:
        return datetime.fromtimestamp(info.last_modified).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


def matches(info: SessionInfo, query: str) -> bool:
    """Every word of ``query`` occurs in the session's title or first prompt."""
    hay = f"{info.title}\n{info.preview}".casefold()
    return all(word in hay for word in query.casefold().split())


class SessionListCache(QObject):
    """The session list, loaded off the GUI thread and kept between uses."""

    changed = Signal()  # a refresh finished: sessions() / loaded may differ

    def __init__(self, parent: QObject | None = None, *,
                 store_factory: StoreFactory = default_store,
                 runner: Runner = thread_runner) -> None:
        super().__init__(parent)
        self._store_factory = store_factory
        self._runner = runner
        self._key: Any = None
        self._sessions: list[SessionInfo] = []
        self._loaded = False
        self._loading = False
        self._again = False

    @property
    def loaded(self) -> bool:
        """True once a list was loaded for the current backend and directory."""
        return self._loaded

    @property
    def loading(self) -> bool:
        return self._loading

    def sessions(self) -> list[SessionInfo]:
        return list(self._sessions)

    def refresh(self) -> None:
        """Reload in the background; ``changed`` fires when the result is in."""
        try:
            key, store = self._store_factory()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Assistant sessions: no session store: {}", exc)
            return
        if key != self._key:  # other backend or directory: the old list is not ours
            self._key, self._sessions, self._loaded = key, [], False
        if self._loading:
            self._again = True
            return
        self._loading = True
        self._runner(lambda: store.list_sessions(limit=CACHE_LIMIT),
                     lambda infos, k=key: self._done(k, infos),
                     lambda exc, k=key: self._done(k, None, exc))

    def _done(self, key: Any, infos: list[SessionInfo] | None,
              exc: Exception | None = None) -> None:
        self._loading = False
        if exc is not None:
            logger.debug("Assistant sessions: listing failed: {}", exc)
        if key == self._key:
            if infos is not None:
                self._sessions = list(infos)
            self._loaded = True
            self.changed.emit()
        if self._again or key != self._key:
            self._again = False
            self.refresh()


class SessionBrowserDialog(QDialog):
    """Search past sessions, preview one, resume it."""

    def __init__(self, cache: SessionListCache, parent: QWidget | None = None, *,
                 store_factory: StoreFactory = default_store,
                 runner: Runner = thread_runner) -> None:
        super().__init__(parent)
        self.setWindowTitle("Assistant sessions")
        self.resize(820, 520)
        self._cache = cache
        self._store_factory = store_factory
        self._runner = runner
        self._preview_for: str | None = None
        self.selected_session_id: str | None = None

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search sessions")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("Search sessions")
        self.list = QListWidget()
        self.list.setAccessibleName("Sessions")
        self.preview = QTextBrowser()
        self.preview.setAccessibleName("Session transcript")
        self.status = QLabel()
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.list)
        splitter.addWidget(self.preview)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.resume_button = self.buttons.addButton(
            "Resume", QDialogButtonBox.ButtonRole.AcceptRole)
        self.resume_button.setEnabled(False)

        layout = QVBoxLayout(self)
        layout.addWidget(self.search)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.buttons)

        self.search.textChanged.connect(self._fill)
        self.list.currentItemChanged.connect(self._on_current_changed)
        self.list.itemDoubleClicked.connect(lambda _item: self._resume())
        self.resume_button.clicked.connect(self._resume)
        self.buttons.rejected.connect(self.reject)
        cache.changed.connect(self._fill)

        self._fill()
        cache.refresh()

    def _current_id(self) -> str | None:
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def _fill(self, *_args) -> None:
        keep = self._current_id()
        query = self.search.text()
        infos = [i for i in self._cache.sessions() if matches(i, query)]
        self.list.blockSignals(True)
        self.list.clear()
        for info in infos:
            when = format_when(info)
            item = QListWidgetItem(f"{info.title}\n{when}" if when else info.title)
            item.setData(Qt.ItemDataRole.UserRole, info.session_id)
            if info.preview:
                item.setToolTip(info.preview[:400])
            self.list.addItem(item)
            if info.session_id == keep:
                self.list.setCurrentItem(item)
        self.list.blockSignals(False)
        if not self._cache.loaded:
            self.status.setText("Loading sessions…")
        elif not infos:
            self.status.setText("No matching sessions" if query.strip()
                                else "No saved sessions")
        else:
            self.status.setText(f"{len(infos)} session{'s' if len(infos) != 1 else ''}")
        if self._current_id() != keep:
            self._on_current_changed()

    def _on_current_changed(self, *_args) -> None:
        session_id = self._current_id()
        self.resume_button.setEnabled(session_id is not None)
        if session_id == self._preview_for:
            return
        self._preview_for = session_id
        if session_id is None:
            self.preview.clear()
            return
        self.preview.setPlainText("Loading…")
        try:
            _key, store = self._store_factory()
        except Exception as exc:  # noqa: BLE001
            self.preview.setPlainText(f"Could not open the session store: {exc}")
            return
        self._runner(lambda: store.load_transcript(session_id),
                     lambda entries, s=session_id: self._show_transcript(s, entries),
                     lambda exc, s=session_id: self._show_transcript(s, [], exc))

    def _show_transcript(self, session_id: str, entries: list[TranscriptEntry],
                         exc: Exception | None = None) -> None:
        from shiboken6 import isValid

        if not isValid(self) or session_id != self._preview_for:
            return  # the dialog closed, or the selection moved on, while this loaded
        if exc is not None:
            self.preview.setPlainText(f"Could not load this session: {exc}")
            return
        parts = []
        for entry in entries:
            if not entry.text:
                continue
            who = "You" if entry.role == "user" else "Assistant"
            parts.append(f"{who}:\n{entry.text}")
        self.preview.setPlainText("\n\n".join(parts) or "This session has no messages.")

    def _resume(self) -> None:
        session_id = self._current_id()
        if session_id is None:
            return
        self.selected_session_id = session_id
        self.accept()
