"""One path from "run this story" to a finished live run, shared by the Stories menu and
the Stories panel: preflight -> LiveStoryRun + overlay -> toast + finished dialog."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QWidget


class Launcher(QObject):
    """Per main window. ``run_started(run)`` when a run begins, ``run_done(summary)`` at the
    end (after the finished dialog is shown)."""

    run_started = Signal(object)
    run_done = Signal(dict)

    _instances: dict[int, Launcher] = {}

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self.window = window
        self.run: Any = None
        self.overlay: Any = None
        self.preflight: Any = None
        self.finished: Any = None

    @classmethod
    def for_window(cls, window: QWidget) -> Launcher:
        inst = cls._instances.get(id(window))
        if inst is None:
            inst = cls(window)
            cls._instances[id(window)] = inst
            window.destroyed.connect(lambda *_: cls._instances.pop(id(window), None))
        return inst

    def open_preflight(self, path: Path, repeat: int | None = None) -> bool:
        """Show the preflight for *path*; False if it is not a valid story or a run is on."""
        from lightfall.stories.host import LiveHost
        from lightfall.stories.live import active_run
        from lightfall.stories.model import StoryError, load_story
        from lightfall.stories.ui.menu import _remember
        from lightfall.stories.ui.preflight import PreflightDialog
        from lightfall.ui.toast import ToastManager

        if active_run() is not None:
            ToastManager.get_instance().warning("A story is already running")
            return False
        try:
            story = load_story(path)
        except (StoryError, OSError) as e:
            ToastManager.get_instance().error("Not a valid story", str(e).split("\n", 1)[0])
            return False
        _remember(path)
        host = LiveHost(self.window)
        self.preflight = PreflightDialog(story, path, host_label=host.label, parent=self.window)
        if repeat:
            self.preflight.repeat.setValue(repeat)
        self.preflight.confirmed.connect(
            lambda n, cp: self.start(path, repeat=n, checkpoint=cp, host=host))
        self.preflight.open()
        return True

    def start(self, path: Path, *, repeat: int, checkpoint: bool, host: Any = None) -> Any:
        from lightfall.stories.live import LiveStoryRun
        from lightfall.stories.ui.overlay import StoryOverlay

        self.run = LiveStoryRun(path, repeat=repeat, checkpoint=checkpoint, host=host)
        self.overlay = StoryOverlay(self.run, self.window)
        self.run.all_finished.connect(self._on_finished)
        self.run_started.emit(self.run)
        self.run.start()
        return self.run

    def _on_finished(self, summary: dict) -> None:
        from lightfall.stories.ui.menu import FinishedDialog
        from lightfall.ui.toast import ToastManager

        ok = summary.get("passed") == summary.get("total")
        aborted = summary.get("outcomes", {}).get("aborted")
        title = "Story aborted" if aborted else ("Story passed" if ok else "Story failed")
        toast = ToastManager.get_instance()
        (toast.success if ok else toast.warning)(
            title, f"{self.run.story.title}: {summary.get('passed')}/{summary.get('total')}")
        self.finished = FinishedDialog(self.run, summary, self.window)
        self.finished.open()
        self.run_done.emit(summary)
