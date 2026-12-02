"""The Stories menu (phase 3; the Stories panel replaces it in phase 4): run a story file
in the live app, through the preflight, with the overlay, then show how it went."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from lightfall.utils.logging import logger

RECENT_PREF = "stories.recent"
RECENT_MAX = 5


def _recent() -> list[str]:
    try:
        from lightfall.ui.preferences.manager import PreferencesManager

        value = PreferencesManager.get_instance().get(RECENT_PREF, []) or []
        return [str(v) for v in value if Path(str(v)).exists()][:RECENT_MAX]
    except Exception:  # noqa: BLE001
        return []


def _remember(path: Path) -> None:
    try:
        from lightfall.ui.preferences.manager import PreferencesManager

        items = [str(path)] + [p for p in _recent() if p != str(path)]
        PreferencesManager.get_instance().set(RECENT_PREF, items[:RECENT_MAX])
    except Exception:  # noqa: BLE001
        logger.debug("stories: could not save recent files", exc_info=True)


class FinishedDialog(QDialog):
    """How the run went, the report, and the checkpoint restore offer."""

    def __init__(self, run: Any, summary: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.run, self.summary = run, summary
        self.setWindowTitle(f"Story finished: {run.story.title}")
        lay = QVBoxLayout(self)
        outcomes = ", ".join(f"{k} {v}" for k, v in sorted(summary.get("outcomes", {}).items()))
        lay.addWidget(QLabel(f"<b>{summary.get('passed', 0)}/{summary.get('total', 0)} "
                             f"passed</b> ({outcomes}) — ${summary.get('cost_usd', 0):.2f}"))
        buttons = QDialogButtonBox()
        self.report_button = buttons.addButton("Open report", QDialogButtonBox.ButtonRole.ActionRole)
        self.folder_button = buttons.addButton("Open folder", QDialogButtonBox.ButtonRole.ActionRole)
        self.report_button.clicked.connect(lambda: self._open(Path(summary["dir"]) / "report.md"))
        self.folder_button.clicked.connect(lambda: self._open(Path(summary["dir"])))
        self.changed = run.changed_since_checkpoint() if run.checkpoint is not None else []
        self.restore_button = None
        if self.changed:
            names = ", ".join(r["name"] for r in self.changed[:8])
            more = f" and {len(self.changed) - 8} more" if len(self.changed) > 8 else ""
            label = QLabel(f"Moved since the checkpoint: {names}{more}.")
            label.setWordWrap(True)
            lay.addWidget(label)
            self.restore_button = buttons.addButton("Restore checkpoint",
                                                    QDialogButtonBox.ButtonRole.ActionRole)
            self.restore_button.clicked.connect(self._restore)
        close = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        close.clicked.connect(self.accept)
        lay.addWidget(buttons)

    @staticmethod
    def _open(path: Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _restore(self) -> None:
        try:
            self.run.restore_checkpoint()
            self.restore_button.setEnabled(False)
            self.restore_button.setText("Restore queued")
        except Exception as e:  # noqa: BLE001 - e.g. the session may not run plans
            from lightfall.ui.toast import ToastManager

            ToastManager.get_instance().error("Restore failed", str(e))


class StoriesMenu(QObject):
    """The Stories menu on the main window; runs go through the shared ``Launcher``."""

    def __init__(self, window: QWidget, menu: QMenu) -> None:
        super().__init__(window)
        self.window, self.menu = window, menu
        menu.aboutToShow.connect(self._rebuild)
        self._rebuild()

    @property
    def launcher(self):
        from lightfall.stories.ui.launch import Launcher

        return Launcher.for_window(self.window)

    def _rebuild(self) -> None:
        from lightfall.stories.live import active_run

        self.menu.clear()
        busy = active_run() is not None
        panel = QAction("Open Stories panel", self.menu)
        panel.triggered.connect(self.open_panel)
        self.menu.addAction(panel)
        run_file = QAction("Run story file…", self.menu)
        run_file.setEnabled(not busy)
        run_file.triggered.connect(self.pick_file)
        self.menu.addAction(run_file)
        recent = _recent()
        if recent:
            self.menu.addSeparator()
            for p in recent:
                a = QAction(Path(p).name, self.menu)
                a.setToolTip(p)
                a.setEnabled(not busy)
                a.triggered.connect(lambda _=False, p=p: self.open_preflight(Path(p)))
                self.menu.addAction(a)

    def open_panel(self) -> None:
        try:
            dm = getattr(self.window, "_docking_manager", None)
            if dm is not None:
                dm.show_panel(PANEL_ID)
        except Exception:  # noqa: BLE001
            logger.exception("stories: could not open the Stories panel")

    def pick_file(self) -> None:
        from lightfall.stories.runner import RESULTS_ROOT

        start = str(Path(_recent()[0]).parent) if _recent() else str(RESULTS_ROOT.parent)
        path, _ = QFileDialog.getOpenFileName(self.window, "Run story file", start,
                                              "Stories (*.story.yaml *.story.yml)")
        if path:
            self.open_preflight(Path(path))

    def open_preflight(self, path: Path) -> None:
        self.launcher.open_preflight(path)


PANEL_ID = "lightfall.panels.stories"


def install(window: QWidget) -> StoriesMenu:
    """Add the Stories menu to *window*'s menu bar (before Help)."""
    bar = window.menuBar()
    menu = QMenu("&Stories", bar)
    help_action = next((a for a in bar.actions() if a.text().replace("&", "") == "Help"), None)
    if help_action is not None:
        bar.insertMenu(help_action, menu)
    else:
        bar.addMenu(menu)
    return StoriesMenu(window, menu)
