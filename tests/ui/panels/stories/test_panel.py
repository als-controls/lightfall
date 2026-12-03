"""Stories panel: library, editor, suggestions, run view, results, run wiring (no tokens)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtWidgets import QMainWindow

from lightfall.ui.panels.stories import models
from lightfall.ui.surface.tree import HIDDEN_PROPERTY

GOOD = """# a comment that only the YAML tab keeps
title: Move it
tags: [smoke]
story: Set sample_lift to 5.
expect:
  - sample_lift ends at 5.
"""


@pytest.fixture
def dirs(tmp_path):
    user, shared, results = tmp_path / "mine", tmp_path / "shared", tmp_path / "results"
    user.mkdir()
    shared.mkdir()
    results.mkdir()
    (user / "move.story.yaml").write_text(GOOD, encoding="utf-8")
    (shared / "other.story.yaml").write_text(GOOD.replace("Move it", "Other"), encoding="utf-8")
    return user, shared, results


@pytest.fixture
def panel(qtbot, dirs, monkeypatch):
    from lightfall.ui.panels.stories.panel import StoriesPanel

    user, shared, results = dirs
    monkeypatch.setattr(models, "_writable",
                        lambda p: p.exists() and not str(p).startswith(str(shared)))
    monkeypatch.setattr(models, "user_stories_dir", lambda: user)
    monkeypatch.setattr("lightfall.stories.suggest.known_names",
                        lambda: (["sample_lift", "DetectorDiodeCurrent"], ["scan", "count"]))
    p = StoriesPanel(user_dir=user, extra_folders=[shared], results_root=results, recent=[],
                     shared=[], plugins=[])
    qtbot.addWidget(p)
    return p


def _titles(panel):
    out = []
    stack = [panel.tree.topLevelItem(i) for i in range(panel.tree.topLevelItemCount())]
    while stack:
        it = stack.pop(0)
        if it.data(0, Qt.ItemDataRole.UserRole):
            out.append(it.text(0))
        stack.extend(it.child(i) for i in range(it.childCount()))
    return out


def test_library_lists_sources_and_tags(panel, dirs):
    user, shared, _ = dirs
    tops = [panel.tree.topLevelItem(i).text(0) for i in range(panel.tree.topLevelItemCount())]
    assert tops[0] == "My stories" and tops[1] == "shared  (read-only)"
    assert sorted(_titles(panel)) == ["Move it", "Other"]
    assert panel.tree.topLevelItem(0).child(0).text(0) == "smoke"


def test_selecting_loads_the_editor(panel, dirs):
    user, _, _ = dirs
    assert panel.select(user / "move.story.yaml")
    assert panel.editor.title.text() == "Move it"
    assert [panel.editor.expect.item(i).text() for i in range(panel.editor.expect.count())] == \
        ["sample_lift ends at 5."]
    assert panel.editor.save_button.isEnabled() and not panel.editor.save_copy_button.isVisible()


def test_invalid_edit_disables_save_and_valid_save_round_trips(panel, dirs):
    user, _, _ = dirs
    panel.select(user / "move.story.yaml")
    ed = panel.editor
    ed.story.setPlainText("")
    ed.title.setText("")
    assert ed.error.text().startswith("title:") and not ed.save_button.isEnabled()
    ed.title.setText("Move it better")
    ed.story.setPlainText("Set sample_lift to 6.")
    assert ed.dirty and panel.tabs.tabText(0) == "Story *"
    assert ed.save()
    saved = (user / "move.story.yaml").read_text(encoding="utf-8")
    story, err = models.parse_text(saved)
    assert err is None and story.title == "Move it better" and story.story == "Set sample_lift to 6."
    assert "# a comment" not in saved  # the form rewrites the file (D2)
    assert "Move it better" in _titles(panel)


def test_yaml_tab_saves_as_typed(panel, dirs):
    user, _, _ = dirs
    panel.select(user / "move.story.yaml")
    ed = panel.editor
    ed.tabs.setCurrentIndex(1)
    text = ed.yaml.toPlainText().replace("Set sample_lift to 5.", "Set sample_lift to 7.")
    ed.yaml.setPlainText(text)
    assert ed.save()
    saved = (user / "move.story.yaml").read_text(encoding="utf-8")
    assert saved == text and "# a comment" in saved


def test_yaml_tab_refuses_to_switch_back_while_invalid(panel, dirs):
    user, _, _ = dirs
    panel.select(user / "move.story.yaml")
    ed = panel.editor
    ed.tabs.setCurrentIndex(1)
    ed.yaml.setPlainText("title: [broken")
    ed.tabs.setCurrentIndex(0)
    assert ed.tabs.currentIndex() == 1 and ed.error.text().startswith("YAML:")
    assert not ed.save_button.isEnabled()


def test_read_only_story_saves_a_copy_to_my_stories(panel, dirs):
    user, shared, _ = dirs
    panel.select(shared / "other.story.yaml")
    ed = panel.editor
    assert not ed.save_button.isEnabled() and ed.save_copy_button.isVisibleTo(ed)
    ed.title.setText("Other, mine")
    copy = ed.save_copy()
    assert copy.parent == user and copy.name == "other-mine.story.yaml"
    assert (shared / "other.story.yaml").read_text(encoding="utf-8") == \
        GOOD.replace("Move it", "Other")


def test_suggestions_are_unchecked_and_dropped_unless_ticked(panel, dirs):
    user, _, _ = dirs
    panel.select(user / "move.story.yaml")
    ed = panel.editor
    ed.add_suggestions(["No other device moved.", "sample_lift ends at 5.",
                        "Exactly one run was recorded."])
    assert ed.expect.count() == 3  # the duplicate is skipped
    ed.expect.item(2).setCheckState(Qt.CheckState.Checked)
    assert ed.form_data()["expect"] == ["sample_lift ends at 5.", "Exactly one run was recorded."]


class _FakeConv(QObject):
    finished = Signal(object)


def test_suggest_button_uses_a_conversation_and_writes_nothing(panel, dirs, monkeypatch):
    from lightfall.stories import suggest

    user, _, _ = dirs
    panel.select(user / "move.story.yaml")
    conv = _FakeConv()
    seen = {}

    def fake_start(title, given, story, window, **kw):
        seen["story"] = story
        return conv, lambda: suggest.Suggestion(["No other device moved."], 0.004)

    monkeypatch.setattr(suggest, "start_suggestion", fake_start)
    before = (user / "move.story.yaml").read_text(encoding="utf-8")
    panel.editor.suggest()
    assert not panel.editor.suggest_button.isEnabled()
    conv.finished.emit(None)
    assert seen["story"] == "Set sample_lift to 5."
    assert panel.editor.expect.count() == 2 and "$0.004" in panel.editor.suggest_status.text()
    assert (user / "move.story.yaml").read_text(encoding="utf-8") == before


def test_parse_suggestions():
    from lightfall.stories.suggest import parse_suggestions, prompt_for

    assert parse_suggestions('Sure: {"expect": ["a", " ", "b"]}') == ["a", "b"]
    assert parse_suggestions("- one\n* two\nnot this") == ["one", "two"]
    assert parse_suggestions("nothing") == []
    assert "Devices: a, b" in prompt_for("T", "", "s", ["b", "a"], [])


def test_run_view_formats_and_receives_events_from_a_worker_thread(qtbot):
    from lightfall.stories.trace import Trace
    from lightfall.ui.panels.stories.run_view import RunView, format_event

    assert format_event({"t": 1.0, "kind": "actor_tool", "tool": "ui_act",
                         "input": json.dumps({"action": "click",
                                              "target": {"role": "tab", "name": "Plans"}})}) \
        == "    1.0s  actor: click 'Plans'"
    assert "sample_lift: 0 → 5" in format_event(
        {"t": 2, "kind": "device_change", "name": "sample_lift", "old": 0, "new": 5})
    assert format_event({"t": 0, "kind": "note"}) is None

    view = RunView()
    qtbot.addWidget(view)

    class Run(QObject):
        stage_changed = Signal(str)
        trace_started = Signal(object)
        all_finished = Signal(dict)
        repeat = 1

        class story:  # noqa: N801
            title = "T"

    run, trace = Run(), Trace()
    view.attach(run)
    run.trace_started.emit(trace)
    t = threading.Thread(target=lambda: trace.add("run_start", plan="scan", uid="abcdef12-x"))
    t.start()
    t.join()
    qtbot.waitUntil(lambda: view.timeline.count() == 2, timeout=2000)
    assert "run started: scan (abcdef12)" in view.timeline.item(1).text()
    run.stage_changed.emit("act")
    assert "act" in view.header.text()


def _result(root: Path, name: str, story: Path, report: str):
    d = root / name
    (d / "run-01" / "screenshots").mkdir(parents=True)
    (d / "run-01" / "screenshots" / "final.png").write_bytes(b"\x89PNG\r\n")
    (d / "report.md").write_text(report, encoding="utf-8")
    (d / "result.json").write_text(json.dumps({
        "passed": 1, "total": 1, "cost_usd": 0.1, "outcomes": {"passed": 1},
        "runs": [{"file": str(story), "hash": "h", "started": "2026-12-02T09:00", "live": True}]}),
        encoding="utf-8")
    return d


def test_results_view_renders_links_and_reruns(panel, dirs, qtbot, monkeypatch):
    from lightfall.ui.panels.stories import results_view

    user, _, results = dirs
    uid = "41c1f8ee-ad7d-4f60-857e-3eb06545b125"
    d = _result(results, "r1", user / "move.story.yaml",
                f"# Story: Move it\n\nrun uid {uid}\n\n- runs: `scan` (41c1f8ee)\n")
    models._HISTORY_CACHE.clear()
    panel.refresh()
    panel.select(user / "move.story.yaml")
    view = panel.results_view
    assert view.list.count() == 1 and "live" in view.list.item(0).text()
    md = results_view.linkify((d / "report.md").read_text(encoding="utf-8"), d)
    assert f"({results_view.RUN_SCHEME}:{uid})" in md and "final.png" in md
    opened = []
    monkeypatch.setattr(results_view, "open_run", lambda w, u: opened.append(u))
    view._on_link(QUrl(f"{results_view.RUN_SCHEME}:{uid}"))
    assert opened == [uid]
    asked = []
    monkeypatch.setattr(panel, "run_selected", lambda n: asked.append(n))
    view.rerun_requested.disconnect()
    view.rerun_requested.connect(panel.run_selected)
    view.rerun_n.setValue(3)
    view.rerun_n_button.click()
    assert asked == [3]


class FakeLauncher(QObject):
    run_started = Signal(object)
    run_done = Signal(dict)

    def __init__(self):
        super().__init__()
        self.run = None
        self.overlay = None
        self.preflights = []

    def open_preflight(self, path, repeat=None):
        self.preflights.append((path, repeat))
        return True


class FakeRun(QObject):
    stage_changed = Signal(str)
    trace_started = Signal(object)
    all_finished = Signal(dict)

    def __init__(self, path):
        super().__init__()
        self.story_path = path
        self.repeat = 1
        self.checkpoint = None

        class S:
            title = "Move it"
        self.story = S()


def test_run_from_the_panel_hides_it_from_the_surface_until_done(panel, dirs, monkeypatch):
    from lightfall.stories import live

    user, _, results = dirs
    launcher = FakeLauncher()
    monkeypatch.setattr(panel, "_launcher_if_any", lambda: launcher)
    panel._launcher = launcher
    launcher.run_started.connect(panel._on_run_started)
    launcher.run_done.connect(panel._on_run_done)
    panel.select(user / "move.story.yaml")
    assert panel.run_selected(None)
    assert launcher.preflights == [(user / "move.story.yaml", None)]

    run = FakeRun(user / "move.story.yaml")
    launcher.run = run
    monkeypatch.setattr(live, "_ACTIVE", run)
    launcher.run_started.emit(run)
    assert panel.property(HIDDEN_PROPERTY) is True
    assert panel.tabs.currentWidget() is panel.run_view and not panel.run_button.isEnabled()

    d = _result(results, "r2", user / "move.story.yaml", "# done\n")
    monkeypatch.setattr(live, "_ACTIVE", None)
    models._HISTORY_CACHE.clear()
    launcher.run_done.emit({"dir": str(d), "passed": 1, "total": 1})
    assert panel.property(HIDDEN_PROPERTY) is False
    assert panel.tabs.currentWidget() is panel.results_view
    assert panel.results_view.current().dir == d and panel.run_button.isEnabled()


def test_launcher_presets_the_repeat_count(qtbot, dirs, monkeypatch):
    from lightfall.stories.ui import launch, preflight

    user, _, _ = dirs
    w = QMainWindow()
    qtbot.addWidget(w)
    monkeypatch.setattr(preflight.PreflightDialog, "open", lambda self: None)
    monkeypatch.setattr("lightfall.stories.host.LiveHost._backend_name",
                        staticmethod(lambda: "test"))
    lau = launch.Launcher.for_window(w)
    assert launch.Launcher.for_window(w) is lau
    assert lau.open_preflight(user / "move.story.yaml", repeat=3)
    assert lau.preflight.repeat.value() == 3


def test_publish_is_hidden_without_publishable_scopes(panel, dirs):
    user, _, _ = dirs
    panel.scope_state = lambda: ((), {}, None)
    panel.select(user / "move.story.yaml")
    assert not panel.publish_button.isVisibleTo(panel)
    assert panel.publish_selected() is None


def test_publish_opens_the_shared_content_dialog_with_the_story(panel, dirs, monkeypatch):
    from lightfall.scopes.client import ContentPolicy
    from lightfall.ui.dialogs import content_publish_dialog as cpd

    user, shared, _ = dirs
    opened = []

    class FakeDialog(QObject):
        finished = Signal(int)

        def __init__(self, item, scopes, roles, policy, *, client, run, parent):
            super().__init__()
            opened.append((item, scopes))

        def open(self):
            pass

    monkeypatch.setattr(cpd, "ContentPublishDialog", FakeDialog)
    panel.scope_state = lambda: (("facility", "branch:7.0.1.1"),
                                 {"branch:7.0.1.1": "maintainer"}, ContentPolicy())
    panel.client_factory = lambda: object()
    panel.select(user / "move.story.yaml")
    assert panel.publish_button.isVisibleTo(panel) and panel.publish_button.isEnabled()
    assert panel.publish_selected() is not None
    item, scopes = opened[0]
    assert (item.type, item.name, item.path) == ("story", "move", user / "move.story.yaml")
    assert scopes == ["branch:7.0.1.1"]
    panel.select(shared / "other.story.yaml")  # not mine: no publish
    assert not panel.publish_button.isEnabled() and panel.publish_selected() is None


def test_publish_refuses_a_name_the_server_would_refuse(panel, dirs):
    from lightfall.scopes.client import ContentPolicy

    user, _, _ = dirs
    bad = user / "has space.story.yaml"
    bad.write_text(GOOD.replace("Move it", "Spaced"), encoding="utf-8")
    panel.refresh()
    panel.scope_state = lambda: (("branch:x",), {"branch:x": "maintainer"}, ContentPolicy())
    panel.select(bad)
    assert panel.publish_selected() is None and "Rename the file" in panel.info.text()
