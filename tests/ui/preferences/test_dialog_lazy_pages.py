"""PreferencesDialog builds a form page's rows on the page's first visit, not at open.

Opening the dialog used to build every page under the global stylesheet (seventeen
pages, a few thousand widgets) before the first one could show. Now the sidebar, the
scope header and the empty ``_FormPage`` shells exist from the start, and a page's
``SettingsForm`` is built when the user first selects it. Everything that worked
across all pages before must still work with pages that were never visited.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QWidget
from test_dialog_scopes import (
    BEAMLINE,
    LOCAL,
    USER,
    CustomPlugin,
    FakePrefs,
    FormPlugin,
    header,
)

from lightfall.ui.preferences.dialog import PreferencesDialog
from lightfall.ui.preferences.form.header import APPROVAL_SCOPE_TEXT
from lightfall.ui.preferences.form.items import ActionItem
from lightfall.ui.preferences.form.row import SettingRow
from lightfall.ui.preferences.form.schema import Action, Section, SettingField, Text, Toggle
from lightfall.ui.preferences.form.view import SettingsForm

PAGES = 6
FIELDS = 5
# Measured with this fixture: 173 QWidgets with one page built, 613 with all six (about
# 90 per page). A second page would already break the budget.
WIDGET_BUDGET = 220


def key(page: int, field: int) -> str:
    return f"p{page}.k{field}"


class _Probe:
    """A run-on-show action that records when it ran and finishes at once."""

    def __init__(self) -> None:
        self.runs = 0
        self.ran = threading.Event()

    def run(self, _values):
        self.runs += 1
        self.ran.set()
        return "ok"


@pytest.fixture
def env(monkeypatch):
    prefs = FakePrefs()
    prefs.default = USER
    probe = _Probe()
    plugins = []
    for i in range(PAGES):
        fields = [SettingField(key(i, j), Text(), label=key(i, j)) for j in range(FIELDS)]
        for j in range(FIELDS):
            # p5 can only be set at the beamline; every other page at user + beamline
            prefs.allowed[key(i, j)] = {BEAMLINE} if i == 5 else {USER, BEAMLINE}
        items: list = list(fields)
        if i == 3:
            items.append(Action("Probe", run=probe.run, run_on_show=True))
        plugins.append(FormPlugin(f"p{i}", [Section(f"Section {i}", items)], priority=i))
    prefs.allowed[key(0, 0)] = {USER, LOCAL, BEAMLINE}
    custom = CustomPlugin()
    infos = [SimpleNamespace(instance=p) for p in (*plugins, custom)]
    registry = SimpleNamespace(get_ready_by_type=lambda _t: list(infos))
    services = SimpleNamespace(get=lambda _cls: registry)
    monkeypatch.setattr(
        "lightfall.core.services.ServiceRegistry.get_instance", classmethod(lambda cls: services)
    )
    monkeypatch.setattr(
        "lightfall.ui.preferences.manager.PreferencesManager.get_instance",
        classmethod(lambda cls: prefs),
    )
    return SimpleNamespace(prefs=prefs, plugins=plugins, custom=custom, probe=probe)


def make_dialog(qtbot, env, **kwargs) -> PreferencesDialog:
    dialog = PreferencesDialog(**kwargs)
    qtbot.addWidget(dialog)
    return dialog


def built(dialog) -> list[str]:
    return sorted(f._plugin.name for f in dialog.findChildren(SettingsForm))


def rows(dialog, name) -> list[SettingRow]:
    form = next(f for f in dialog.findChildren(SettingsForm) if f._plugin.name == name)
    return form.findChildren(SettingRow)


def set_text(qtbot, row: SettingRow, text: str) -> None:
    from PySide6.QtWidgets import QLineEdit

    line = row.editor.findChild(QLineEdit)
    line.clear()
    qtbot.keyClicks(line, text)


# Widget budget ---------------------------------------------------------------------


def test_only_the_first_page_is_built_at_open(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert built(dialog) == ["p0"]
    assert len(dialog.findChildren(SettingRow)) == FIELDS
    assert len(dialog.findChildren(QWidget)) < WIDGET_BUDGET
    # the sidebar still lists every page, in order
    assert dialog._page_names == [f"p{i}" for i in range(PAGES)] + ["custom"]
    assert dialog._sidebar.count() == PAGES + 1


def test_visiting_a_page_builds_it_once(qtbot, env):
    dialog = make_dialog(qtbot, env)
    assert dialog.select_page("p3")
    assert built(dialog) == ["p0", "p3"]
    assert len(rows(dialog, "p3")) == FIELDS
    dialog.select_page("p0")
    dialog.select_page("p3")
    assert built(dialog) == ["p0", "p3"]  # revisits reuse the form
    for name in ("p1", "p2", "p4", "p5"):
        dialog.select_page(name)
    assert built(dialog) == [f"p{i}" for i in range(PAGES)]
    assert len(dialog.findChildren(QWidget)) > 2 * WIDGET_BUDGET  # the budget was real


def test_initial_page_builds_only_that_page(qtbot, env):
    dialog = make_dialog(qtbot, env, initial_page="p4")
    assert built(dialog) == ["p4"]
    assert dialog._stack.currentIndex() == dialog._page_names.index("p4")
    assert len(rows(dialog, "p4")) == FIELDS


def test_unknown_initial_page_falls_back_to_the_first(qtbot, env):
    dialog = make_dialog(qtbot, env, initial_page="nope")
    assert built(dialog) == ["p0"]
    assert dialog._stack.currentIndex() == 0


def test_custom_pages_are_still_built_up_front(qtbot, env):
    dialog = make_dialog(qtbot, env)
    assert env.custom.widget is not None
    assert dialog._stack.widget(dialog._page_names.index("custom")).widget() is env.custom.widget


# Behaviour with unvisited pages --------------------------------------------------------


def test_saving_with_unvisited_pages_writes_only_the_edit(qtbot, env):
    dialog = make_dialog(qtbot, env)
    set_text(qtbot, rows(dialog, "p0")[1], "hello")
    assert built(dialog) == ["p0"]
    dialog.accept()
    assert env.prefs.calls == [("set", key(0, 1), "hello", USER)]
    assert env.plugins[0].after_save_calls == [(USER, {key(0, 1): "hello"})]
    assert all(p.after_save_calls == [] for p in env.plugins[1:])


def test_apply_with_unvisited_pages_keeps_them_unbuilt(qtbot, env):
    dialog = make_dialog(qtbot, env)
    set_text(qtbot, rows(dialog, "p0")[0], "x")
    assert dialog._apply() is True
    assert built(dialog) == ["p0"]
    assert rows(dialog, "p0")[0].editor.value() == "x"


def test_scope_chosen_before_a_visit_applies_when_the_page_is_built(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog.select_scope(BEAMLINE)
    assert built(dialog) == ["p0"]
    dialog.select_page("p2")
    form = next(f for f in dialog.findChildren(SettingsForm) if f._plugin.name == "p2")
    assert form.scope == BEAMLINE
    assert [r.key for r in rows(dialog, "p2")] == [key(2, j) for j in range(FIELDS)]
    dialog.select_scope(USER)
    assert form.scope == USER
    assert dialog.current_scope() == USER


def test_scope_switch_rebuilds_only_built_pages(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog.select_page("p1")
    dialog.select_scope(BEAMLINE)
    assert built(dialog) == ["p0", "p1"]
    for name in ("p0", "p1"):
        form = next(f for f in dialog.findChildren(SettingsForm) if f._plugin.name == name)
        assert form.scope == BEAMLINE


def test_scopes_changed_signal_with_unvisited_pages(qtbot, env):
    dialog = make_dialog(qtbot, env)
    env.prefs.allowed[key(2, 0)] = {BEAMLINE}  # p2 loses its user-scope field while unbuilt
    env.prefs.scopes_changed.emit(None)
    assert built(dialog) == ["p0"]
    dialog.select_page("p2")
    assert [r.key for r in rows(dialog, "p2")] == [key(2, j) for j in range(1, FIELDS)]


def test_remote_change_before_the_first_visit_shows_on_the_visit(qtbot, env):
    dialog = make_dialog(qtbot, env)
    env.prefs.push(USER, key(2, 3), "from-server")  # subscribed, but the page has no rows yet
    assert built(dialog) == ["p0"]
    dialog.select_page("p2")
    assert rows(dialog, "p2")[3].editor.value() == "from-server"
    env.prefs.push(USER, key(2, 3), "again")  # now it has rows: they follow
    assert rows(dialog, "p2")[3].editor.value() == "again"


def test_awaiting_approval_change_for_an_unvisited_page_is_harmless(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog._on_awaiting_changed(key(4, 0))
    dialog._on_awaiting_changed("not.a.key")
    assert built(dialog) == ["p0"]


def test_invalid_input_check_covers_only_built_pages(qtbot, env):
    dialog = make_dialog(qtbot, env)
    assert dialog._invalid_labels() == []
    dialog.select_scope(BEAMLINE)  # not refused: unvisited pages hold no typed input
    assert dialog.current_scope() == BEAMLINE


# Header -----------------------------------------------------------------------------


def test_approval_header_follows_the_page_built_on_its_first_visit(qtbot, env):
    env.prefs.needs_approval = lambda k, scope: k.startswith("p2.")
    dialog = make_dialog(qtbot, env)
    h = header(dialog)
    assert h._state.text() == ""
    dialog.select_page("p2")
    assert h._state.text() == APPROVAL_SCOPE_TEXT
    assert not any(r.approval_note_shown() for r in rows(dialog, "p2"))
    dialog.select_page("p1")
    assert h._state.text() == ""


def test_page_with_nothing_at_the_scope_is_dimmed_before_it_is_built(qtbot, env):
    from lightfall.ui.preferences.form.editors import muted_color

    dialog = make_dialog(qtbot, env)
    item = dialog._sidebar.item(dialog._page_names.index("p5"))
    assert item.foreground().color() == muted_color(dialog)
    assert built(dialog) == ["p0"]

    dialog.select_page("p5")
    page = dialog._stack.currentWidget().widget()
    labels = [lbl.text() for lbl in page.findChildren(QLabel) if lbl.isVisibleTo(page)]
    assert "Nothing on this page can be set at User — u1." in labels
    buttons = [b for b in page.findChildren(QPushButton) if b.isVisibleTo(page)]
    assert [b.text() for b in buttons] == ["Beamline 7.0.1"]
    form = next(f for f in dialog.findChildren(SettingsForm) if f._plugin.name == "p5")
    assert not form.isVisibleTo(page)

    qtbot.mouseClick(buttons[0], Qt.LeftButton)
    assert dialog.current_scope() == BEAMLINE
    assert form.isVisibleTo(page)
    assert len(rows(dialog, "p5")) == FIELDS
    assert item.data(Qt.ItemDataRole.ForegroundRole) is None


# Plugin hooks -------------------------------------------------------------------------


def test_on_show_action_runs_on_the_first_visit_only(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog.show()
    qtbot.waitExposed(dialog)
    qtbot.wait(50)
    assert env.probe.runs == 0  # the page was not visited
    dialog.select_page("p3")
    assert env.probe.ran.wait(2)
    item = dialog.findChild(ActionItem)
    qtbot.waitUntil(lambda: not item.is_running, timeout=2000)
    dialog.select_page("p0")
    dialog.select_page("p3")
    qtbot.wait(50)
    assert env.probe.runs == 1


def test_cancel_reverts_preview_of_every_plugin(qtbot, env):
    dialog = make_dialog(qtbot, env)
    dialog.reject()
    assert all(p.reverted == 1 for p in env.plugins)
    assert env.custom.reverted == 1


def test_preview_fires_for_an_edit_on_a_page_built_later(qtbot, env):
    previews: list[object] = []
    env.plugins[2].preview = lambda values: previews.append(values.get(key(2, 0)))
    dialog = make_dialog(qtbot, env)
    dialog.select_page("p2")
    set_text(qtbot, rows(dialog, "p2")[0], "abc")
    assert previews and previews[-1] == "abc"


def test_toggle_page_edit_and_save_from_a_late_visit(qtbot, env):
    """An edit on a page built after a scope switch is written at that scope."""
    env.plugins[1]._sections = [Section("T", [SettingField(key(1, 0), Toggle(), label="t")])]
    dialog = make_dialog(qtbot, env)
    dialog.select_scope(BEAMLINE)
    dialog.select_page("p1")
    from PySide6.QtWidgets import QComboBox

    combo = rows(dialog, "p1")[0].editor.findChild(QComboBox)
    combo.setCurrentIndex(combo.findText("On"))
    dialog.accept()
    assert env.prefs.calls == [("set", key(1, 0), True, BEAMLINE)]
