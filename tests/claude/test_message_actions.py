"""Copy, quote and send-again on chat messages."""
from __future__ import annotations

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QFrame, QToolButton

from lightfall.agents import attachments as att
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture


def _cards(w):  # noqa: F811
    return [c for c in w.findChildren(QFrame, "chatCard") if hasattr(c, "_message_actions")]


def _button(card, action):
    return next(b for b in card._message_actions.findChildren(QToolButton)
                if b.property("action") == action)


def test_assistant_message_copies_its_markdown_source(w):  # noqa: F811
    w._append_assistant_message("The peak is at **1250 µm**.\n\n- one\n- two")
    (card,) = _cards(w)
    _button(card, "copy").click()
    assert QApplication.clipboard().text() == "The peak is at **1250 µm**.\n\n- one\n- two"
    assert _button(card, "resend").isHidden()


def test_copy_takes_the_selection_when_there_is_one(w):  # noqa: F811
    w._append_assistant_message("alpha beta gamma")
    (card,) = _cards(w)
    w._find_body_label(card).setSelection(6, 4)
    _button(card, "copy").click()
    assert QApplication.clipboard().text() == "beta"


def test_quote_puts_the_message_in_the_input_after_what_is_typed(w):  # noqa: F811
    w._append_assistant_message("line one\n\nline two")
    w.input_field.setPlainText("about this:")
    _button(_cards(w)[0], "quote").click()
    assert w.input_field.toPlainText() == "about this:\n> line one\n>\n> line two\n\n"
    assert w.input_field.textCursor().atEnd()
    assert w.agent.sent == []


def test_user_message_can_be_sent_again_with_its_attachments(w, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(att, "attachments_dir", lambda: tmp_path)
    prompt = att.compose("scan it", [att.Attachment("device", "sample_lift", text="Device x")])
    w.submit_user_prompt(prompt)
    w.agent.complete()
    card = _cards(w)[0]
    assert card._message_source == "scan it"  # copy/quote: what was typed, no tags
    assert not _button(card, "resend").isHidden()
    _button(card, "resend").click()
    assert w.agent.sent == [prompt, prompt] and w._is_busy


def test_send_again_waits_for_the_running_turn(w):  # noqa: F811
    w.submit_user_prompt("one")
    _button(_cards(w)[0], "resend").click()
    assert w.agent.sent == ["one"]
    assert "when this turn has finished" in w.input_field.placeholderText()


def test_streamed_reply_gets_actions_once_it_is_complete(w):  # noqa: F811
    w._on_partial_block_started("b1", "text")
    w._on_partial_text("b1", "Half a ")
    (card,) = _cards(w)
    QApplication.sendEvent(card, QEvent(QEvent.Type.Enter))
    assert card._message_actions.isHidden()  # nothing to act on yet
    w._on_partial_text("b1", "sentence.")
    w._on_partial_block_finished("b1")
    QApplication.sendEvent(card, QEvent(QEvent.Type.Enter))
    assert not card._message_actions.isHidden()
    _button(card, "copy").click()
    assert QApplication.clipboard().text() == "Half a sentence."
    QApplication.sendEvent(card, QEvent(QEvent.Type.Leave))
    assert card._message_actions.isHidden()


def test_thinking_and_system_lines_have_no_actions(w):  # noqa: F811
    w._append_thinking_message("hmm")
    w._append_system_message("Conversation reset")
    assert _cards(w) == []


def test_header_height_does_not_change_on_hover(w):  # noqa: F811
    w.show()
    w._append_assistant_message("hello")
    (card,) = _cards(w)
    QApplication.processEvents()
    before = card.sizeHint().height()
    QApplication.sendEvent(card, QEvent(QEvent.Type.Enter))
    QApplication.processEvents()
    assert card.sizeHint().height() == before
