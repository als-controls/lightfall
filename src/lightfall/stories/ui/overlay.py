"""While a story drives the live window: a border and banner with a large Abort, an
Abort shortcut, and pausing when the user touches the window (spec §10.2).

Real input is spontaneous input that arrives while the surface is not acting
(``surface.act.acting()``): QTest's input goes through the window-system interface too, so
``spontaneous()`` alone cannot tell the actor from the user. Pausing
cannot freeze an agent mid-turn; it makes the surface refuse ``ui_act`` until Resume."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.surface import act as surface_act
from lightfall.ui.surface.tree import HIDDEN_PROPERTY

ABORT_SHORTCUT = "Ctrl+Shift+Q"
PAUSE_REASON = "the user is using the window"
_INPUT = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
          QEvent.Type.KeyPress, QEvent.Type.Wheel}
_STAGE_TEXT = {"prepare": "preparing", "act": "acting", "settle": "waiting for the engine",
               "check": "checking", "verify": "verifying (no more actions)",
               "finish": "finishing", "restore": "restoring the checkpoint"}


def _hide_from_surface(w: QWidget) -> None:
    w.setProperty(HIDDEN_PROPERTY, True)


class _Border(QFrame):
    """A coloured frame over the whole window, transparent to the mouse."""

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        _hide_from_surface(self)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setStyleSheet("QFrame { border: 4px solid #d9822b; background: transparent; }")
        self.setGeometry(window.rect())


class Banner(QFrame):
    """The top banner: what is running, the stage, and Abort."""

    def __init__(self, window: QWidget, title: str, on_abort) -> None:
        super().__init__(window)
        _hide_from_surface(self)
        self.setObjectName("storyBanner")
        self.setStyleSheet("#storyBanner { background: #d9822b; } QLabel { color: white; }")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 8, 4)
        self.label = QLabel()
        lay.addWidget(self.label, 1)
        self.abort_button = QPushButton(f"Abort story  ({ABORT_SHORTCUT})")
        self.abort_button.setAccessibleName("Abort story")
        self.abort_button.setMinimumHeight(32)
        self.abort_button.clicked.connect(on_abort)
        lay.addWidget(self.abort_button)
        self._title = title
        self.set_stage("prepare")

    def set_stage(self, stage: str, paused: bool = False) -> None:
        text = f"Story running: {self._title} — {_STAGE_TEXT.get(stage, stage)}"
        self.label.setText(text + ("  ·  PAUSED" if paused else ""))


class PauseDialog(QDialog):
    """Asked when real input arrives while the actor drives the window."""

    def __init__(self, parent: QWidget, on_resume, on_abort) -> None:
        super().__init__(parent)
        _hide_from_surface(self)
        self.setWindowTitle("Story paused")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("You used the window, so the story is paused: the actor cannot "
                             "act until you resume.\nUse the window as you need, then "
                             "resume or abort."))
        buttons = QDialogButtonBox()
        self.resume_button = buttons.addButton("Resume", QDialogButtonBox.ButtonRole.AcceptRole)
        self.abort_button = buttons.addButton("Abort story",
                                              QDialogButtonBox.ButtonRole.DestructiveRole)
        self.resume_button.clicked.connect(on_resume)
        self.abort_button.clicked.connect(on_abort)
        lay.addWidget(buttons)


class InputWatcher(QObject):
    """Application event filter: spontaneous input outside the story's own UI pauses."""

    def __init__(self, on_input, ignore: list[QWidget]) -> None:
        super().__init__()
        self._on_input = on_input
        self._ignore = ignore
        self.enabled = False

    def _ours(self, obj: Any) -> bool:
        w = obj if isinstance(obj, QWidget) else None
        while w is not None:
            if w in self._ignore or w.property(HIDDEN_PROPERTY):
                return True
            w = w.parentWidget()
        return False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if (self.enabled and event.type() in _INPUT and event.spontaneous()
                and not surface_act.acting() and not self._ours(obj)):
            self._on_input()
        return False  # never swallow the user's input


class StoryOverlay(QObject):
    """Shows the run on *window* while *run* (a ``LiveStoryRun``) is active."""

    def __init__(self, run: Any, window: QWidget) -> None:
        super().__init__(window)
        self.run, self.window = run, window
        self.border = _Border(window)
        self.banner = Banner(window, run.story.title, self.abort)
        self.pause_dialog: PauseDialog | None = None
        self.watcher = InputWatcher(self._on_real_input, [self.banner])
        self.shortcut = QShortcut(QKeySequence(ABORT_SHORTCUT), window)
        self.shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self.shortcut.activated.connect(self.abort)
        window.installEventFilter(self)
        from PySide6.QtWidgets import QApplication

        QApplication.instance().installEventFilter(self.watcher)
        run.stage_changed.connect(self._on_stage)
        self._layout()
        self.border.show()
        self.banner.show()
        self.banner.raise_()

    def _layout(self) -> None:
        r = self.window.rect()
        self.border.setGeometry(r)
        h = self.banner.sizeHint().height()
        self.banner.setGeometry(0, 0, r.width(), h)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if obj is self.window and event.type() == QEvent.Type.Resize:
            self._layout()
        return False

    # --- run events --------------------------------------------------------------------
    def _on_stage(self, stage: str) -> None:
        if stage == "done":
            self.close()
            return
        # Only the actor's own driving pauses; the verifier never touches the window.
        self.watcher.enabled = stage == "act" and not self.run.inject
        self.banner.set_stage(stage, paused=bool(surface_act.paused()))
        self.banner.raise_()

    def _on_real_input(self) -> None:
        if surface_act.paused():
            return
        surface_act.set_paused(PAUSE_REASON)
        self.banner.set_stage(self.run.stage, paused=True)
        self.pause_dialog = PauseDialog(self.window, self.resume, self.abort)
        self.watcher._ignore.append(self.pause_dialog)
        self.pause_dialog.open()

    def resume(self) -> None:
        surface_act.set_paused(None)
        self._close_pause()
        self.banner.set_stage(self.run.stage)

    def abort(self) -> None:
        self._close_pause()
        surface_act.set_paused(None)
        self.run.abort()

    def _close_pause(self) -> None:
        if self.pause_dialog is not None:
            self.pause_dialog.close()
            self.pause_dialog.deleteLater()
            self.pause_dialog = None

    def close(self) -> None:
        from PySide6.QtWidgets import QApplication

        surface_act.set_paused(None)
        self._close_pause()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self.watcher)
        self.window.removeEventFilter(self)
        self.shortcut.setEnabled(False)
        for w in (self.border, self.banner):
            w.hide()
            w.deleteLater()
