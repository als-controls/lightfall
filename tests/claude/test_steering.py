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
    assert w._is_busy and w.send_button.accessibleName() == "Cancel"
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


# --- Spoken prompts (submit_user_prompt) ---

def _busy(w, steer=True):  # noqa: F811
    w.agent.can_steer = lambda: steer
    assert w.submit_user_prompt("one") == "sent"


def test_spoken_prompt_steers_the_running_turn(w):  # noqa: F811
    _busy(w)
    w.input_field.setPlainText("half-typed draft")
    assert w.submit_user_prompt("use 20 points") == "steered"
    assert w.agent.sent == ["one", "use 20 points"]
    assert len(w.voice_queue) == 0
    assert w.input_field.toPlainText() == "half-typed draft"
    assert "YOU · STEERING" in " ".join(_labels(w)).upper()


def test_spoken_prompt_queues_when_the_backend_cannot_steer(w):  # noqa: F811
    _busy(w, steer=False)
    assert w.submit_user_prompt("two") == "queued"
    assert w.agent.sent == ["one"] and _texts(w) == ["two"]


def test_spoken_prompt_does_not_overtake_queued_ones(w, qtbot):  # noqa: F811
    _busy(w)
    _type(w, qtbot, "afterwards, home the stage", Qt.KeyboardModifier.ControlModifier)
    assert w.submit_user_prompt("and then park") == "queued"
    assert w.agent.sent == ["one"]
    assert _texts(w) == ["afterwards, home the stage", "and then park"]


def test_spoken_prompt_queues_while_a_permission_card_waits(w):  # noqa: F811
    _busy(w)
    w.agent.permission_requested.emit("r1", "Bash", {"command": "ls"})
    assert w.submit_user_prompt("yes") == "queued"
    assert w.agent.sent == ["one"] and _texts(w) == ["yes"]


def test_spoken_prompt_queues_while_a_cancel_settles(w):  # noqa: F811
    _busy(w)
    w._cancel_query()
    assert w.submit_user_prompt("never mind") == "queued"
    assert w.agent.sent == ["one"]
    w.agent.settle_cancel()
    assert w.agent.sent == ["one", "never mind"]


def test_spoken_answer_to_a_question_card_is_not_steered(w):  # noqa: F811
    _busy(w)
    w.agent.question_requested.emit(
        "q1", [{"question": "Proceed?", "header": "Go", "multiSelect": False,
                "options": [{"label": "Yes", "description": ""},
                            {"label": "No", "description": ""}]}])
    assert w.submit_user_prompt("yes") == "answered"
    assert w.agent.sent == ["one"] and len(w.voice_queue) == 0
