"""The Results tab: earlier results of the selected story, each report rendered, with links
to screenshots, runs and folders, and Rerun."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.panels.stories import models

RUN_SCHEME = "lightfall-run"
DATA_BROWSER_ID = "lightfall.panels.tiled_browser"
_UID_IN_REPORT = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
_SHORT_UID = re.compile(r"\(([0-9a-f]{8})\)")


def linkify(markdown: str, run_dir: Path) -> str:
    """Rewrite run uids as ``lightfall-run:`` links and append the run screenshots."""
    text = _UID_IN_REPORT.sub(lambda m: f"[{m.group(1)}]({RUN_SCHEME}:{m.group(1)})", markdown)
    text = _SHORT_UID.sub(lambda m: f"([{m.group(1)}]({RUN_SCHEME}:{m.group(1)}))", text)
    shots = sorted(run_dir.glob("run-*/screenshots/*.png"))
    if shots:
        text += "\n\n## Screenshots\n\n" + "\n".join(
            f"- [{p.parent.parent.name}: {p.name}]({QUrl.fromLocalFile(str(p)).toString()})"
            for p in shots)
    return text


class ImageDialog(QDialog):
    def __init__(self, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(path.name)
        lay = QVBoxLayout(self)
        area = QScrollArea()
        label = QLabel()
        label.setPixmap(QPixmap(str(path)))
        area.setWidget(label)
        lay.addWidget(area)
        self.resize(1100, 750)


def open_run(window: Any, uid: str) -> str | None:
    """Select *uid* in the Data Browser; returns a reason when it cannot."""
    dm = getattr(window, "_docking_manager", None)
    if dm is None:
        return "no Data Browser in this window"
    dm.show_panel(DATA_BROWSER_ID)
    panel = dm.get_panel(DATA_BROWSER_ID)
    select = getattr(panel, "action_select_record", None)
    if not callable(select) or not select(uid):
        return "this run is not in this session's catalog"
    return None


class ResultsView(QWidget):
    rerun_requested = Signal(int)
    restore_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        split = QSplitter()
        self.list = QListWidget()
        self.list.setAccessibleName("Results")
        self.list.setMaximumWidth(320)
        split.addWidget(self.list)
        self.browser = QTextBrowser()
        self.browser.setAccessibleName("Report")
        self.browser.setOpenLinks(False)
        split.addWidget(self.browser)
        split.setStretchFactor(1, 1)
        lay.addWidget(split, 1)
        row = QHBoxLayout()
        self.status = QLabel()
        row.addWidget(self.status, 1)
        self.folder_button = QPushButton("Open folder")
        self.folder_button.setAccessibleName("Open results folder")
        self.restore_button = QPushButton("Restore checkpoint")
        self.restore_button.setAccessibleName("Restore checkpoint")
        self.rerun_button = QPushButton("Rerun")
        self.rerun_button.setAccessibleName("Rerun")
        self.rerun_n = QSpinBox()
        self.rerun_n.setAccessibleName("Rerun count")
        self.rerun_n.setRange(1, 50)
        self.rerun_n.setValue(3)
        self.rerun_n_button = QPushButton("Rerun ×n")
        self.rerun_n_button.setAccessibleName("Rerun n times")
        for w in (self.folder_button, self.restore_button, self.rerun_button, self.rerun_n,
                  self.rerun_n_button):
            row.addWidget(w)
        lay.addLayout(row)
        self.results: list[models.Result] = []
        self.list.currentRowChanged.connect(self._show)
        self.browser.anchorClicked.connect(self._on_link)
        self.folder_button.clicked.connect(self._open_folder)
        self.rerun_button.clicked.connect(lambda: self.rerun_requested.emit(1))
        self.rerun_n_button.clicked.connect(lambda: self.rerun_requested.emit(self.rerun_n.value()))
        self.restore_button.clicked.connect(self.restore_requested)
        self.restore_button.setVisible(False)
        self.set_results([])

    def set_results(self, results: list[models.Result], select_dir: Path | None = None) -> None:
        self.results = results
        self.list.blockSignals(True)
        self.list.clear()
        for r in results:
            kind = "live" if r.live else "headless"
            item = QListWidgetItem(f"{r.started[:16].replace('T', ' ')}  {kind}  "
                                   f"{r.outcome}  {r.passed}/{r.total}  ${r.cost:.2f}")
            item.setToolTip(str(r.dir))
            self.list.addItem(item)
        self.list.blockSignals(False)
        has = bool(results)
        for w in (self.folder_button,):
            w.setEnabled(has)
        if not has:
            self.browser.setMarkdown("No results yet. Run the story to see its report here.")
            return
        row = 0
        if select_dir is not None:
            row = next((i for i, r in enumerate(results) if r.dir == select_dir), 0)
        self.list.setCurrentRow(row)
        self._show(row)

    def current(self) -> models.Result | None:
        row = self.list.currentRow()
        return self.results[row] if 0 <= row < len(self.results) else None

    def _show(self, row: int) -> None:
        if not 0 <= row < len(self.results):
            return
        r = self.results[row]
        report = r.dir / "report.md"
        try:
            text = report.read_text(encoding="utf-8")
        except OSError:
            text = f"No report.md in `{r.dir}`."
        self.browser.setMarkdown(linkify(text, r.dir))
        self.status.setText(str(r.dir))

    def _on_link(self, url: QUrl) -> None:
        if url.scheme() == RUN_SCHEME:
            reason = open_run(self.window(), url.path())
            self.status.setText(f"Run {url.path()[:8]}: {reason}" if reason else
                                f"Run {url.path()[:8]} selected in the Data Browser")
            return
        if url.isLocalFile() and url.toLocalFile().lower().endswith(".png"):
            ImageDialog(Path(url.toLocalFile()), self).open()
            return
        QDesktopServices.openUrl(url)

    def _open_folder(self) -> None:
        r = self.current()
        if r is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(r.dir)))
