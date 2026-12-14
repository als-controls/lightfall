"""Typing while the agent works: Enter steers the running turn, Ctrl+Enter queues."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from tests.claude.test_submit_user_prompt import _texts, w  # noqa: F401 - fixture


def _labels(w):  # noqa: F811
    return [lbl.text() for lbl in w.findChildren(QLabel)]


def _type(w, qtbot, text, modifier=Qt.KeyboardModifier.NoModifier):  # noqa: F811
    w.input_field.setPlainText(text)
    qtbot.keyClick(w.input_field, Qt.Key.Key_Return, modifier)


def test_enter_while_busy_steers_the_running_turn(w, qtbot):  # noqa: F811
    w.agent.can_steer = lambda: True
    w.submit_user_prompt("scan the sample")
    assert w._is_busy and w.input_field.isEnabled()

    _type(w, qtbot, "use 20 points, not 10")

    assert w.agent.sent == ["scan the sample", "use 20 points, not 10"]
    assert w.input_field.toPlainText() == ""
    assert len(w.voice_queue) == 0
    assert w._is_busy and w.send_button.text() == "Cancel"
    assert "YOU · STEERING" in " ".join(_labels(w)).upper()


def test_enter_while_busy_queues_when_the_backend_cannot_steer(w, qtbot):  # noqa: F811
    w.agent.can_steer = lambda: False
    w.submit_user_prompt("one")
    _type(w, qtbot, "two")
    assert w.agent.sent == ["one"] and _texts(w) == ["two"]
    assert "Queued" in w.input_field.placeholderText()
    w.agent.complete()
    assert w.agent.sent == ["one", "two"]


def test_ctrl_enter_while_busy_queues_until_the_turn_ends(w, qtbot):  # noqa: F811
    w.agent.can_steer = lambda: True
    w.submit_user_prompt("one")
    _type(w, qtbot, "afterwards, home the stage", Qt.KeyboardModifier.ControlModifier)
    assert w.agent.sent == ["one"] and _texts(w) == ["afterwards, home the stage"]
    assert w.input_field.toPlainText() == ""
    w.agent.complete()
    assert w.agent.sent == ["one", "afterwards, home the stage"]


def test_ctrl_enter_when_idle_just_sends(w, qtbot):  # noqa: F811
    _type(w, qtbot, "hello", Qt.KeyboardModifier.ControlModifier)
    assert w.agent.sent == ["hello"] and len(w.voice_queue) == 0


def test_input_is_closed_while_a_cancel_settles(w, qtbot):  # noqa: F811
    w.agent.can_steer = lambda: True
    w.submit_user_prompt("one")
    w._cancel_query()
    assert not w.input_field.isEnabled()
    w.agent.settle_cancel()
    assert w.input_field.isEnabled() and not w._is_busy


def test_blank_input_while_busy_sends_nothing(w, qtbot):  # noqa: F811
    w.agent.can_steer = lambda: True
    w.submit_user_prompt("one")
    _type(w, qtbot, "   ")
    assert w.agent.sent == ["one"] and len(w.voice_queue) == 0
