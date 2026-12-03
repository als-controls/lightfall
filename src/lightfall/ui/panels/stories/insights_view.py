"""The Summary and Friction tabs: pass rates per version and model, the expectations
that fail most, and what agents struggled with (``lightfall.stories.results`` /
``friction``)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QCheckBox, QTextBrowser, QVBoxLayout, QWidget


def _records(root: Path):
    from lightfall.stories import results

    return results.load_results(root)


def _for_story(records, path: Path | None):
    if path is None:
        return []
    from lightfall.stories.sources import story_identity, story_name

    ids = {story_identity(path), str(Path(path).resolve())}
    name = story_name(Path(path))
    return [r for r in records if r.story_id in ids or r.story_key == name]


def summary_markdown(records) -> str:
    from lightfall.stories import results

    if not records:
        return "No results for this story yet."
    rows = results.summarize(records, ("version", "model"))
    lines = [f"## {records[-1].title}", "", "### By version and model", "",
             results.summary_markdown(rows, ("version", "model")), ""]
    rates = results.expectation_rates(records)
    if rates:
        lines += ["### Expectations, the most failed first", "",
                  "| expectation | passed |", "|---|---|"]
        lines += [f"| {e} | {k}/{n} |" for e, k, n in rates]
    return "\n".join(lines)


def friction_markdown(records) -> str:
    from lightfall.stories import friction

    groups = friction.group(friction.collect(records))
    if not groups:
        return "No friction reported."
    return friction.backlog_markdown(groups)


class _Browser(QTextBrowser):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.setAccessibleName(name)
        self.setOpenLinks(False)
        self.anchorClicked.connect(lambda url: QDesktopServices.openUrl(QUrl(url)))


class SummaryView(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        self.browser = _Browser("Story summary")
        lay.addWidget(self.browser)

    def show_story(self, path: Path | None, root: Path) -> None:
        self.browser.setMarkdown(summary_markdown(_for_story(_records(root), path)))


class FrictionView(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        self.all_stories = QCheckBox("All stories")
        self.all_stories.setAccessibleName("Friction from all stories")
        lay.addWidget(self.all_stories)
        self.browser = _Browser("Friction backlog")
        lay.addWidget(self.browser)
        self._path: Path | None = None
        self._root: Path | None = None
        self.all_stories.toggled.connect(lambda _on: self._render())

    def show_story(self, path: Path | None, root: Path) -> None:
        self._path, self._root = path, root
        self._render()

    def _render(self) -> None:
        if self._root is None:
            return
        records = _records(self._root)
        if not self.all_stories.isChecked():
            records = _for_story(records, self._path)
        self.browser.setMarkdown(friction_markdown(records))
