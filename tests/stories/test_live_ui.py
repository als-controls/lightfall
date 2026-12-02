"""Live-run UI: overlay and pause gate, preflight, finished dialog, Stories menu."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QObject, Signal
from PySide6.QtWidgets import QLineEdit, QMainWindow, QVBoxLayout, QWidget

from lightfall.ui.surface import act as surface_act

STORY = """title: Move a thing
story: Set sample_lift to 5.
expect:
  - sample_lift ends at 5.
touches: {devices: [sample_lift], plans: [scan]}
repeat: 2
"""


@pytest.fixture
def story_file(tmp_path):
    p = tmp_path / "move.story.yaml"
    p.write_text(STORY, encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def _unpaused(monkeypatch):
    surface_act.set_paused(None)
    monkeypatch.setattr(surface_act, "_QUIET_UNTIL", 0.0)  # no grace left from earlier acts
    monkeypatch.setattr(surface_act, "_ACTING", 0)
    yield
    surface_act.set_paused(None)


class FakeRun(QObject):
    stage_changed = Signal(str)

    def __init__(self, story):
        super().__init__()
        self.story, self.stage, self.inject = story, "act", False
        self.aborted = 0
        self.checkpoint = None

    def abort(self):
        self.aborted += 1


class Spontaneous:
    """Stands in for a window-system event: QTest input is never spontaneous."""

    def __init__(self, kind=QEvent.Type.MouseButtonPress, spontaneous=True):
        self._kind, self._sp = kind, spontaneous

    def type(self):
        return self._kind

    def spontaneous(self):
        return self._sp


def _window(qtbot):
    w = QMainWindow()
    central = QWidget()
    QVBoxLayout(central).addWidget(QLineEdit())
    w.setCentralWidget(central)
    w.resize(800, 500)
    qtbot.addWidget(w)
    w.show()
    return w


def test_real_input_pauses_act_until_resume(qtbot, story_file):
    from lightfall.stories.model import load_story
    from lightfall.stories.ui.overlay import PAUSE_REASON, StoryOverlay

    w = _window(qtbot)
    run = FakeRun(load_story(story_file))
    overlay = StoryOverlay(run, w)
    run.stage_changed.emit("act")
    edit = w.findChild(QLineEdit)

    overlay.watcher.eventFilter(edit, Spontaneous(spontaneous=False))  # the actor's input
    assert surface_act.paused() is None
    overlay.watcher.eventFilter(edit, Spontaneous())                   # the user's input
    assert surface_act.paused() == PAUSE_REASON and overlay.pause_dialog is not None
    with pytest.raises(surface_act.ActError, match="Paused"):
        surface_act.act_sync("fill", {"role": "textbox"}, "x")
    overlay.watcher.eventFilter(overlay.banner.abort_button, Spontaneous())  # our own banner
    overlay.resume()
    assert surface_act.paused() is None and overlay.pause_dialog is None

    run.stage_changed.emit("verify")                                   # no pausing now
    overlay.watcher.eventFilter(edit, Spontaneous())
    assert surface_act.paused() is None
    overlay.banner.abort_button.click()
    assert run.aborted == 1
    run.stage_changed.emit("done")


def test_overlay_is_not_part_of_the_surface(qtbot, story_file):
    from lightfall.stories.model import load_story
    from lightfall.stories.ui.overlay import StoryOverlay
    from lightfall.ui.surface.render import render
    from lightfall.ui.surface.tree import build_root

    w = _window(qtbot)
    StoryOverlay(FakeRun(load_story(story_file)), w)
    assert "Abort story" not in render([build_root(w)])


def test_preflight_shows_the_story_and_confirms(qtbot, story_file, tmp_path):
    from lightfall.stories.model import load_story
    from lightfall.stories.ui.preflight import WARNING, PreflightDialog, describe

    dlg = PreflightDialog(load_story(story_file), story_file, host_label="live app (sim)",
                          results_root=tmp_path / "none")
    qtbot.addWidget(dlg)
    fields = describe(dlg)
    assert "sample_lift, scan" in fields["touches"] and "not a limit" in fields["touches"]
    assert fields["cost"] == "unknown (first run)" and fields["repeat"] == 2
    assert WARNING in dlg.findChildren(type(dlg.touches_label))[0].text()
    dlg.repeat.setValue(3)
    dlg.checkpoint.setChecked(False)
    with qtbot.waitSignal(dlg.confirmed) as sig:
        dlg.run_button.click()
    assert sig.args == [3, False]


def test_estimated_cost_uses_this_storys_history(tmp_path, story_file):
    import json

    from lightfall.stories.model import story_hash
    from lightfall.stories.ui.preflight import estimated_cost

    h = story_hash(story_file)
    for i, (cost, total, hsh) in enumerate([(1.0, 2, h), (3.0, 1, h), (9.0, 1, "other")]):
        d = tmp_path / f"r{i}"
        d.mkdir()
        (d / "result.json").write_text(json.dumps(
            {"total": total, "cost_usd": cost, "runs": [{"hash": hsh}]}), encoding="utf-8")
    assert estimated_cost(h, tmp_path) == pytest.approx(1.75)  # median of 0.5 and 3.0


def test_finished_dialog_offers_restore_only_when_something_moved(qtbot, story_file):
    from lightfall.stories.model import load_story
    from lightfall.stories.ui.menu import FinishedDialog

    run = FakeRun(load_story(story_file))
    summary = {"dir": str(story_file.parent), "passed": 1, "total": 1,
               "outcomes": {"passed": 1}, "cost_usd": 0.5}
    run.checkpoint = None
    dlg = FinishedDialog(run, summary)
    qtbot.addWidget(dlg)
    assert dlg.restore_button is None

    run.checkpoint = object()
    run.changed_since_checkpoint = lambda: [{"name": "sample_lift", "changed": True}]
    restored = []
    run.restore_checkpoint = lambda: restored.append(1)
    dlg = FinishedDialog(run, summary)
    qtbot.addWidget(dlg)
    dlg.restore_button.click()
    assert restored == [1] and not dlg.restore_button.isEnabled()


def test_stories_menu_sits_before_help(qtbot, monkeypatch, story_file):
    from lightfall.stories.ui import menu as menu_mod

    w = QMainWindow()
    qtbot.addWidget(w)
    w.menuBar().addMenu("&File")
    w.menuBar().addMenu("&Help")
    opened = []
    monkeypatch.setattr(menu_mod.StoriesMenu, "open_preflight", lambda self, p: opened.append(p))
    monkeypatch.setattr(menu_mod.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(story_file), "")))
    sm = menu_mod.install(w)
    titles = [a.text() for a in w.menuBar().actions()]
    assert titles == ["&File", "&Stories", "&Help"]
    sm.pick_file()
    assert opened == [Path(story_file)]


def test_input_while_the_surface_acts_does_not_pause(qtbot, story_file, monkeypatch):
    from lightfall.stories.model import load_story
    from lightfall.stories.ui.overlay import StoryOverlay

    w = _window(qtbot)
    run = FakeRun(load_story(story_file))
    overlay = StoryOverlay(run, w)
    run.stage_changed.emit("act")
    edit = w.findChild(QLineEdit)
    surface_act._begin_input()
    overlay.watcher.eventFilter(edit, Spontaneous())   # the actor's own QTest click
    surface_act._end_input()
    overlay.watcher.eventFilter(edit, Spontaneous())   # still inside the grace period
    assert surface_act.paused() is None
    monkeypatch.setattr(surface_act, "_QUIET_UNTIL", 0.0)
    overlay.watcher.eventFilter(edit, Spontaneous())   # later: the user
    assert surface_act.paused() is not None
    overlay.resume()
    run.stage_changed.emit("done")
