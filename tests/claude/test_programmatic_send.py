"""Messages sent from code never touch the user's draft or attachments (review #8).

``action_send_message``, ``submit_external_prompt`` and ``_deliver_when_ready``
used to write their text into the input field and press Send, replacing an
unsent draft and sweeping the user's staged attachments into the message.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lightfall.claude.widgets import attachments as attach
from lightfall.ui.panels.claude_panel import ClaudePanel
from tests.claude.test_submit_user_prompt import w  # noqa: F401  (fixture)


@pytest.fixture
def staged(w, tmp_path):  # noqa: F811
    path = tmp_path / "notes.txt"
    path.write_text("x")
    w.input_field.setPlainText("half-typed draft")
    assert w._attachments.add(attach.path_attachment(str(path)))
    return w


def _untouched(widget):
    assert widget.input_field.toPlainText() == "half-typed draft"
    assert len(widget._attachments.items()) == 1


def test_widget_send_message_when_idle(staged):
    assert staged.send_message("from code") == "sent"
    assert staged.agent.sent == ["from code"]
    _untouched(staged)


def test_widget_send_message_while_busy_waits_without_touching_the_draft(staged):
    staged.send_message("first")
    result = staged.send_message("second")
    assert result in ("steered", "queued")
    _untouched(staged)


@pytest.fixture
def panel(qtbot, monkeypatch, staged):
    monkeypatch.setattr(ClaudePanel, "_setup_ui", lambda self: None)
    p = ClaudePanel()
    qtbot.addWidget(p)
    p._claude_widget = staged  # no tab surface: the main session is this widget
    return p


def test_panel_action_send_message(panel, staged):
    assert panel.action_send_message("from the logbook")
    assert staged.agent.sent == ["from the logbook"]
    _untouched(staged)


def test_panel_submit_external_prompt(panel, staged):
    assert panel.submit_external_prompt("from the bridge")
    assert staged.agent.sent == ["from the bridge"]
    _untouched(staged)


def test_panel_deliver_when_ready(panel, staged):
    panel._deliver_when_ready(SimpleNamespace(claude_widget=staged), "first message")
    assert staged.agent.sent == ["first message"]
    _untouched(staged)
