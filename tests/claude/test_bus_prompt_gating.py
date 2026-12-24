"""Agent messages wait for open cards and the voice queue (review #21).

The bus submit path checked only "is a turn running", so an auto-accepted
agent message could start a turn while a permission card was still open, or
jump ahead of prompts the user had queued (paused or held). Its Accept
button also blamed every refusal on "agent busy", even when the agent was
idle and the real reason was the user's draft.
"""
from __future__ import annotations

from PySide6.QtWidgets import QLabel

from tests.claude.test_submit_user_prompt import w  # noqa: F401


def _auto(widget):
    widget.bus_endpoint.set_policy("auto")


def test_open_permission_card_holds_an_auto_message(w):  # noqa: F811
    _auto(w)
    w.agent.permission_requested.emit("p1", "move_motor", {})
    assert w.bus_endpoint.deliver("saxs", "hello") == "queued"
    assert w.agent.sent == []


def test_paused_voice_queue_goes_before_an_auto_message(w):  # noqa: F811
    _auto(w)
    w.voice_queue.pause()
    w.voice_queue.push("my own prompt")
    assert w.bus_endpoint.deliver("saxs", "hello") == "queued"
    assert w.agent.sent == []


def test_held_voice_queue_goes_before_an_auto_message(w):  # noqa: F811
    _auto(w)
    w.voice_queue.hold()
    w.voice_queue.push("my own prompt")
    assert w.bus_endpoint.deliver("saxs", "hello") == "queued"
    assert w.agent.sent == []


def test_idle_session_still_takes_an_auto_message(w):  # noqa: F811
    _auto(w)
    assert w.bus_endpoint.deliver("saxs", "hello") == "delivered"
    assert len(w.agent.sent) == 1


def _accept_note(w):  # noqa: F811
    w.bus_endpoint.deliver("saxs", "hello")  # queue policy: a pending card
    card = w._bus_card_widgets[id(w._bus_card_model.entries[0])]
    from PySide6.QtWidgets import QPushButton

    accept = next(b for b in card.findChildren(QPushButton) if b.text() == "Accept")
    accept.click()
    notes = [lbl for lbl in card.findChildren(QLabel) if lbl.text() and not lbl.isHidden()
             and lbl.styleSheet().startswith("color: #ff6666")]
    return notes[0].text() if notes else ""


def test_accept_with_a_draft_names_the_draft_not_busy(w):  # noqa: F811
    w.input_field.setPlainText("half-written thought")
    note = _accept_note(w)
    assert "busy" not in note
    assert "draft" in note
    assert w.agent.sent == []


def test_accept_while_busy_says_busy(w):  # noqa: F811
    w.agent.busy = True
    w._is_busy = True
    assert "busy" in _accept_note(w)


def test_accept_behind_queued_prompts_says_so(w):  # noqa: F811
    w.voice_queue.pause()
    w.voice_queue.push("my own prompt")
    note = _accept_note(w)
    assert "queued" in note and "busy" not in note
    assert w.agent.sent == []
