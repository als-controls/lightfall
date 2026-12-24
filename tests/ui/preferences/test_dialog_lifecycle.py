"""PreferencesDialog is destroyed when it closes, whichever way it closes.

Callers do ``PreferencesDialog(parent).exec()`` and drop the reference. A QDialog with a
parent survives that: the C++ object and every page widget stayed alive under the main
window, one copy per open, and every later theme or font change re-polished them all.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QDialog, QWidget
from test_dialog_scopes import LOCAL, CustomPlugin, FakePrefs, FormPlugin  # same directory

from lightfall.ui.preferences.dialog import PreferencesDialog
from lightfall.ui.preferences.form.items import ActionItem
from lightfall.ui.preferences.form.schema import Action, Section, SettingField, Text, Toggle

_REAL_EXEC = QDialog.exec  # conftest replaces exec() per test; this one needs the real nested loop

KEY = "life.flag"
NAME = "life.name"


class _Gate:
    """A worker that blocks until the test releases it, so its result lands after the close."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.finished = threading.Event()

    def run(self, _values):
        self.started.set()
        self.release.wait(5)
        self.finished.set()
        return "late result"


@pytest.fixture
def env(monkeypatch):
    prefs = FakePrefs()
    prefs.allowed = {KEY: {LOCAL}, NAME: {LOCAL}}
    prefs.default = LOCAL
    prefs.choices = [c for c in prefs.choices if c.scope == LOCAL]
    gate = _Gate()
    form = FormPlugin(
        "main",
        [
            Section(
                "General",
                [
                    SettingField(KEY, Toggle(), label="Flag"),
                    SettingField(NAME, Text(), label="Name"),
                    Action("Probe", run=gate.run, run_on_show=True),
                ],
            ),
        ],
    )
    custom = CustomPlugin()
    infos = [SimpleNamespace(instance=p) for p in (form, custom)]
    registry = SimpleNamespace(get_ready_by_type=lambda _t: list(infos))
    services = SimpleNamespace(get=lambda _cls: registry)
    monkeypatch.setattr(
        "lightfall.core.services.ServiceRegistry.get_instance", classmethod(lambda cls: services)
    )
    monkeypatch.setattr(
        "lightfall.ui.preferences.manager.PreferencesManager.get_instance",
        classmethod(lambda cls: prefs),
    )
    return SimpleNamespace(prefs=prefs, gate=gate, form=form, custom=custom)


def _count(parent: QWidget) -> int:
    return len(parent.findChildren(QObject))


def _close(dialog: PreferencesDialog, how: str) -> None:
    if how == "cancel":
        dialog.reject()
    elif how == "ok":
        dialog.accept()
    else:  # the window's X button
        dialog.close()


@pytest.mark.parametrize("how", ["cancel", "ok", "x"])
def test_dialog_leaves_nothing_behind_on_its_parent(qtbot, env, how):
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    before = _count(parent)

    dialog = PreferencesDialog(parent)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert _count(parent) > before + 10  # the pages really hang off the parent

    _close(dialog, how)
    qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)

    assert parent.findChildren(PreferencesDialog) == []
    assert _count(parent) == before


def test_repeated_opens_do_not_accumulate(qtbot, env):
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    before = _count(parent)
    for _ in range(3):
        dialog = PreferencesDialog(parent)
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.reject()
        qtbot.waitUntil(lambda d=dialog: not shiboken6.isValid(d), timeout=2000)
    assert _count(parent) == before


def test_exec_caller_can_still_read_the_result(qtbot, env, monkeypatch):
    """Deletion is deferred: ``exec()`` returns the code before the object goes."""
    monkeypatch.setattr(QDialog, "exec", _REAL_EXEC)
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    dialog = PreferencesDialog(parent)  # not registered with qtbot: it deletes itself
    QTimer.singleShot(0, dialog.accept)
    assert dialog.exec() == PreferencesDialog.DialogCode.Accepted
    assert dialog.result() == PreferencesDialog.DialogCode.Accepted
    qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)


def test_late_worker_result_after_close_is_dropped(qtbot, env):
    """A run-on-show action still running when the dialog closes must not touch dead widgets."""
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    dialog = PreferencesDialog(parent)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert env.gate.started.wait(2), "the on-show action did not start"
    item = dialog.findChild(ActionItem)
    assert item is not None and item.is_running
    future = item.future

    dialog.reject()
    qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)

    env.gate.release.set()
    qtbot.waitUntil(lambda: future.isFinished(), timeout=5000)
    qtbot.wait(50)  # let the queued result signal be delivered (and dropped)
    assert env.gate.finished.is_set()


def test_subscriptions_are_gone_after_close(qtbot, env):
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    dialog = PreferencesDialog(parent)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert env.prefs.subscribers[KEY]
    dialog.reject()
    qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)
    assert not env.prefs.subscribers[KEY]
    env.prefs.push(LOCAL, KEY, True)  # a late change must not reach the dead form


def test_custom_page_widget_is_destroyed_too(qtbot, env):
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    dialog = PreferencesDialog(parent)
    dialog.show()
    qtbot.waitExposed(dialog)
    widget = env.custom.widget
    assert shiboken6.isValid(widget)
    dialog.close()
    qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)
    assert not shiboken6.isValid(widget)
