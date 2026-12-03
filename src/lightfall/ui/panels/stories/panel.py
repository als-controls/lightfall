"""The Stories panel: library, editor, run view, results (Stories phase 4).

Qt glue only; the logic is in ``stories.models`` (library, history, saving) and
``lightfall.stories`` (runs)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from PySide6.QtCore import QFileSystemWatcher, Qt, QTimer
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.panels.base import BasePanel, PanelMetadata
from lightfall.ui.panels.stories import models
from lightfall.ui.panels.stories.editor import StoryEditor
from lightfall.ui.panels.stories.insights_view import FrictionView, SummaryView
from lightfall.ui.panels.stories.results_view import ResultsView
from lightfall.ui.panels.stories.run_view import RunView
from lightfall.ui.surface.tree import HIDDEN_PROPERTY
from lightfall.utils.logging import logger


def _default_client() -> Any:
    from lightfall.scopes.client import ScopesClient

    return ScopesClient()


_ROLE_PATH = Qt.ItemDataRole.UserRole
_ROLE_WRITABLE = Qt.ItemDataRole.UserRole + 1
_MARK = {"passed": "✔", "failed": "✘", "aborted": "■", "error": "!", None: "·"}


class StoriesPanel(BasePanel):
    panel_metadata: ClassVar[PanelMetadata] = PanelMetadata(
        id="lightfall.panels.stories",
        name="Stories",
        description="Write, run and review stories: tasks an agent plays out in this window",
        icon="mdi.script-text-outline",
        category="Assistant",
        menu_order=40,
        singleton=True,
        default_area="bottom",
        sidebar_order=0,
        proactive_init=False,
        keywords=["stories", "evaluation", "user story", "test"],
    )

    #: (chain, roles, policy) provider and the publish dialog's client; tests replace them.
    scope_state: Any = None
    client_factory: Any = None

    def __init__(self, parent: QWidget | None = None, *, user_dir: Path | None = None,
                 extra_folders: list[Path] | None = None, results_root: Path | None = None,
                 recent: list[str] | None = None, shared: list | None = None,
                 plugins: list | None = None) -> None:
        self._shared = shared
        self._plugins = plugins
        self._user_dir = user_dir
        self._extra = extra_folders
        self._results_root = results_root
        self._recent = recent
        self.rows: list[models.StoryRow] = []
        self.current: models.StoryRow | None = None
        self._launcher: Any = None
        super().__init__(parent)

    # --- layout ------------------------------------------------------------------------
    def _setup_ui(self) -> None:
        self.setProperty(HIDDEN_PROPERTY, False)  # cleared on construction (D5)
        bar = QHBoxLayout()
        self.new_button = QPushButton("New story")
        self.add_folder_button = QPushButton("Add folder…")
        self.refresh_button = QPushButton("Refresh")
        self.run_button = QPushButton("Run")
        self.publish_button = QPushButton("Publish…")
        self.shared_button = QPushButton("Show in Shared Content")
        for b, name in ((self.new_button, "New story"), (self.add_folder_button, "Add folder"),
                        (self.refresh_button, "Refresh stories"), (self.run_button, "Run story"),
                        (self.publish_button, "Publish story"),
                        (self.shared_button, "Show in Shared Content")):
            b.setAccessibleName(name)
            bar.addWidget(b)
        bar.addStretch(1)
        self._layout.addLayout(bar)

        split = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setAccessibleName("Story library")
        self.tree.setHeaderLabels(["Story", "Last", "Passed"])
        self.tree.setColumnWidth(0, 260)
        split.addWidget(self.tree)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("Story tabs")
        self.editor = StoryEditor()
        self.run_view = RunView()
        self.results_view = ResultsView()
        self.tabs.addTab(self.editor, "Story")
        self.tabs.addTab(self.run_view, "Run")
        self.tabs.addTab(self.results_view, "Results")
        self.summary_view = SummaryView()
        self.friction_view = FrictionView()
        self.tabs.addTab(self.summary_view, "Summary")
        self.tabs.addTab(self.friction_view, "Friction")
        rv.addWidget(self.tabs)
        self.info = QLabel()
        self.info.setWordWrap(True)
        rv.addWidget(self.info)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        self._layout.addWidget(split, 1)

        self.new_button.clicked.connect(self.new_story)
        self.add_folder_button.clicked.connect(self.pick_folder)
        self.refresh_button.clicked.connect(self.refresh)
        self.run_button.clicked.connect(lambda: self.run_selected(None))
        self.publish_button.clicked.connect(self.publish_selected)
        self.shared_button.clicked.connect(self.show_in_shared_content)
        self.tree.currentItemChanged.connect(self._on_selected)
        self.editor.dirty_changed.connect(self._on_dirty)
        self.editor.saved.connect(self._on_saved)
        self.results_view.rerun_requested.connect(self.run_selected)
        self.results_view.restore_requested.connect(self._restore)
        self.run_view.abort_requested.connect(self._abort)
        self.run_view.resume_requested.connect(self._resume)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(300)
        self._refresh_timer.timeout.connect(self.refresh)
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(lambda _p: self._refresh_timer.start())
        self._follow_content_sync()
        self.refresh()
        self._update_run_buttons()

    def _follow_content_sync(self) -> None:
        """Refresh when a scoped-content sync installs or removes something."""
        try:
            from lightfall.content.service import ContentSync
            from lightfall.core.services import ServiceRegistry

            sync = ServiceRegistry.get_instance().get(ContentSync, None)
            if sync is not None:
                sync.synced.connect(lambda _r: self._refresh_timer.start())
        except Exception:  # noqa: BLE001 - no scoped content in this session
            logger.debug("stories: no content sync to follow")

    # --- library ---------------------------------------------------------------------
    def sources(self) -> list[models.StorySource]:
        return models.sources(self._user_dir, self._extra, self._recent,
                              shared=self._shared, plugins=self._plugins)

    def refresh(self) -> None:
        selected = self.current.path if self.current else None
        srcs = self.sources()
        self.rows = models.scan(srcs, self._results_root)
        self.tree.blockSignals(True)
        self.tree.clear()
        by_source: dict[Path, QTreeWidgetItem] = {}
        for src in srcs:
            top = QTreeWidgetItem([f"{src.name}{'' if src.writable else '  (read-only)'}"])
            top.setToolTip(0, str(src.path))
            top.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.tree.addTopLevelItem(top)
            by_source[src.path] = top
        pick = None
        for row in self.rows:
            parent = by_source[row.source.path]
            tag = row.tags[0] if row.tags else "untagged"
            group = next((parent.child(i) for i in range(parent.childCount())
                          if parent.child(i).text(0) == tag), None)
            if group is None:
                group = QTreeWidgetItem([tag])
                group.setFlags(Qt.ItemFlag.ItemIsEnabled)
                parent.addChild(group)
            title = row.title + (f"  r{row.revision}" if row.revision is not None else "")
            title += "  ⚠ same story elsewhere" if row.clash else ""
            if row.error:
                title += "  (invalid)"
            item = QTreeWidgetItem([title, _MARK.get(row.history.last_outcome, "·"),
                                    row.history.label()])
            item.setData(0, _ROLE_PATH, str(row.path))
            where = {"shared": f"{row.source.name}, revision {row.revision}",
                     "plugin": f"{row.source.name}: {row.path.name}"}.get(row.source.kind,
                                                                         str(row.path))
            item.setToolTip(0, row.error or where)
            group.addChild(item)
            if selected is not None and row.path == selected:
                pick = item
        self.tree.expandAll()
        self.tree.blockSignals(False)
        self._watch(srcs)
        if pick is not None:
            self.tree.setCurrentItem(pick)
            self._show_results(self.current)

    def _watch(self, srcs: list[models.StorySource]) -> None:
        paths = {str(s.path) for s in srcs if s.path.is_dir()}
        root = self._results_root or models.results_root()
        if root.exists():
            paths.add(str(root))
        stale = set(self._watcher.directories()) - paths
        if stale:
            self._watcher.removePaths(list(stale))
        new = paths - set(self._watcher.directories())
        if new:
            self._watcher.addPaths(list(new))

    def row_for(self, path: Path) -> models.StoryRow | None:
        return next((r for r in self.rows if r.path == path), None)

    def select(self, path: Path) -> bool:
        it = self._find_item(path)
        if it is None:
            return False
        self.tree.setCurrentItem(it)
        return True

    def _find_item(self, path: Path) -> QTreeWidgetItem | None:
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            it = stack.pop()
            if it.data(0, _ROLE_PATH) == str(path):
                return it
            stack.extend(it.child(i) for i in range(it.childCount()))
        return None

    def _on_selected(self, item: QTreeWidgetItem | None, previous: QTreeWidgetItem | None) -> None:
        path = item.data(0, _ROLE_PATH) if item is not None else None
        if not path:
            return
        if self.editor.dirty and not self._confirm_discard():
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(previous)
            self.tree.blockSignals(False)
            return
        row = self.row_for(Path(path))
        self.current = row
        if row is None:
            return
        self.editor.load(row.path, row.writable)
        self._show_results(row)
        self.info.setText(row.error or f"{row.path}")
        self._update_run_buttons()

    def _confirm_discard(self) -> bool:
        answer = QMessageBox.question(self, "Unsaved changes",
                                      "This story has unsaved changes. Discard them?",
                                      QMessageBox.StandardButton.Discard
                                      | QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Discard

    def _show_results(self, row: models.StoryRow | None, select_dir: Path | None = None) -> None:
        if row is None:
            return
        root = self._results_root or models.results_root()
        self.summary_view.show_story(row.path, root)
        self.friction_view.show_story(row.path, root)
        self.results_view.set_results(models.results_for(row.path, self._results_root),
                                      select_dir)
        latest = self.results_view.results[0] if self.results_view.results else None
        launcher = self._launcher_if_any()
        run = getattr(launcher, "run", None)
        can_restore = (run is not None and latest is not None and latest.live
                       and getattr(run, "checkpoint", None) is not None
                       and Path(run.story_path) == row.path)
        self.results_view.restore_button.setVisible(bool(can_restore))

    def _on_dirty(self, dirty: bool) -> None:
        self.tabs.setTabText(0, "Story *" if dirty else "Story")

    def _on_saved(self, path: Path) -> None:
        self.refresh()
        self.select(Path(path))

    # --- actions -----------------------------------------------------------------------
    def new_story(self) -> Path:
        folder = self._user_dir or models.user_stories_dir()
        path = self.editor.new_story(folder)
        self.tabs.setCurrentWidget(self.editor)
        return path

    def pick_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Add a folder of stories")
        if folder:
            models.add_folder(Path(folder))
            self._extra = None
            self.refresh()

    def _launcher_if_any(self) -> Any:
        if self._launcher is None:
            from lightfall.stories.ui.launch import Launcher

            window = self.window()
            if window is None or window is self:
                return None
            self._launcher = Launcher.for_window(window)
            self._launcher.run_started.connect(self._on_run_started)
            self._launcher.run_done.connect(self._on_run_done)
        return self._launcher

    def run_selected(self, repeat: int | None) -> bool:
        if self.current is None or self.current.error:
            return False
        if self.editor.dirty:
            if not self.editor.save():
                self.info.setText("Save the story (or fix it) before running it.")
                return False
        launcher = self._launcher_if_any()
        if launcher is None:
            return False
        return launcher.open_preflight(self.current.path, repeat=repeat)

    def _on_run_started(self, run: Any) -> None:
        self.run_view.attach(run)
        self.tabs.setCurrentWidget(self.run_view)
        self.setProperty(HIDDEN_PROPERTY, True)  # the actor never operates this panel (D5)
        self._update_run_buttons()

    def _on_run_done(self, summary: dict) -> None:
        self.setProperty(HIDDEN_PROPERTY, False)
        self._update_run_buttons()
        self.refresh()
        run = getattr(self._launcher, "run", None)
        if run is not None:
            self.select(Path(run.story_path))
            self._show_results(self.row_for(Path(run.story_path)), Path(summary.get("dir", "")))
        self.tabs.setCurrentWidget(self.results_view)

    def _abort(self) -> None:
        overlay = getattr(self._launcher, "overlay", None)
        run = getattr(self._launcher, "run", None)
        if overlay is not None:
            overlay.abort()
        elif run is not None:
            run.abort()

    def _resume(self) -> None:
        overlay = getattr(self._launcher, "overlay", None)
        if overlay is not None:
            overlay.resume()

    def _restore(self) -> None:
        run = getattr(self._launcher, "run", None)
        try:
            if run is not None:
                run.restore_checkpoint()
                self.results_view.status.setText("Restore queued.")
        except Exception as e:  # noqa: BLE001
            self.results_view.status.setText(f"Restore failed: {e}")
            logger.exception("stories: restore from the panel failed")

    def _update_run_buttons(self) -> None:
        from lightfall.stories.live import active_run

        busy = active_run() is not None
        ok = self.current is not None and not self.current.error
        for b in (self.run_button, self.results_view.rerun_button,
                  self.results_view.rerun_n_button):
            b.setEnabled(ok and not busy)
        mine = ok and self.current.source.kind == "user"
        self.publish_button.setVisible(bool(self._publishable_scopes()))
        self.publish_button.setEnabled(bool(mine))
        self.shared_button.setVisible(bool(self.current and self.current.source.kind == "shared"))

    # --- publishing (D6) -----------------------------------------------------------------
    def _scope_state(self):
        from lightfall.content import actions

        return (self.scope_state or actions.current_scope_state)()

    def _publishable_scopes(self) -> list[str]:
        from lightfall.content import actions

        try:
            chain, roles, _policy = self._scope_state()
            return actions.publishable_scopes(chain, roles)
        except Exception:  # noqa: BLE001
            return []

    def publish_selected(self) -> Any:
        """Open the Shared Content publish dialog for the selected story in My stories."""
        from lightfall.content import actions
        from lightfall.content.publish import LocalItem
        from lightfall.content.store import valid_item

        row = self.current
        if row is None or row.error or row.source.kind != "user":
            return None
        if self.editor.dirty and not self.editor.save():
            self.info.setText("Save the story (or fix it) before publishing it.")
            return None
        if not valid_item("story", row.name):
            self.info.setText(f"Rename the file before publishing: '{row.name}' must use only "
                              "letters, digits, '.', '_' and '-' (64 at most).")
            return None
        chain, roles, policy = self._scope_state()
        scopes = actions.publishable_scopes(chain, roles)
        if not scopes:
            return None
        from lightfall.ui.dialogs.content_publish_dialog import (
            ContentPublishDialog,
            thread_runner,
        )

        client = (self.client_factory or _default_client)()
        dlg = ContentPublishDialog(LocalItem("story", row.name, row.path), scopes, roles, policy,
                                   client=client, run=thread_runner, parent=self)
        dlg.finished.connect(lambda *_: self._refresh_timer.start())
        self._dialogs = [*getattr(self, "_dialogs", []), dlg]
        dlg.open()
        return dlg

    def show_in_shared_content(self) -> None:
        window = self.window()
        dm = getattr(window, "_docking_manager", None)
        if dm is not None:
            dm.show_panel("shared_content")
