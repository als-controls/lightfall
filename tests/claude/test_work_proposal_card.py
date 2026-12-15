"""The work proposal card in the assistant panel: pending, in force, ended."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QWidget

from lightfall.agents.backends import info as info_mod
from lightfall.agents.work_grant import Envelope, Grant
from lightfall.claude import widget as widget_mod
from lightfall.claude.widgets.permission_request import PermissionRequestWidget
from lightfall.claude.widgets.work_proposal import WorkProposalWidget
from tests.claude import test_submit_user_prompt as base
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture

ENVELOPE = {
    "motors": [{"name": "sample_x", "min": 3.0, "max": 8.0, "max_moves": 6}],
    "settings": [{"name": "det_gain", "values": [1, 2], "max_sets": 2}],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "max_minutes": 20,
}
VIEW = {
    "title": "Align <sample>", "summary": "Centre the sample.", "agent": "Assistant",
    "steps": ["Step across the beam", "Scan", "Move to the peak"],
    "envelope": ENVELOPE,
    "motors": [{"name": "sample_x", "now": 5.0, "min": 3.0, "max": 8.0,
                "limits": [0.0, 100.0], "max_travel": 3.0, "max_moves": 6}],
    "settings": [{"name": "det_gain", "now": "2", "allowed": "one of 1, 2", "max_sets": 2}],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "warnings": ["sample_x: the range comes close to a limit"],
}


class WorkAgent(base.FakeAgent):
    work_approval_requested = Signal(str, dict)
    grant_changed = Signal(object)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.work_answers = []
        self.ended = []
        self.grant = None
        self.permission_manager = None

    def respond_to_work_approval(self, request_id, approved, reason=""):
        self.work_answers.append((request_id, approved, reason))

    def end_work_grant(self, reason):
        self.ended.append(reason)
        grant, self.grant = self.grant, None
        if grant is not None:
            grant.end(reason)
            self.grant_changed.emit(grant)
        return grant is not None

    def approve_with_grant(self):
        self.grant = Grant(Envelope.from_dict(ENVELOPE), title="Align")
        self.grant_changed.emit(self.grant)
        return self.grant


@pytest.fixture
def panel(qtbot, monkeypatch):
    monkeypatch.setattr(widget_mod, "QtClaudeAgent", WorkAgent)
    monkeypatch.setattr(info_mod, "backend_info", lambda *a, **k: base._Info())
    target = QWidget()
    qtbot.addWidget(target)
    spec = SimpleNamespace(name="lightfall", description="d", on_message="queue")
    widget = widget_mod.ClaudeAssistantWidget(target_window=target, spec=spec)
    qtbot.addWidget(widget)
    return widget


def _text(widget):
    return " | ".join(lbl.text() for lbl in widget.findChildren(QLabel))


def _card(panel):
    [card] = panel._work_cards.values()
    return card


def test_pending_card_shows_steps_table_terms_and_warnings(panel):
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    card = _card(panel)
    text = _text(card)
    assert "Align &lt;sample&gt;" in card.title_label.text()
    assert "1. Step across the beam\n2. Scan\n3. Move to the peak" in text
    assert "Plan scan: up to 1 run," in text and "Time limit: 20 min" in text
    assert "⚠ sample_x: the range comes close to a limit" in text
    table = card.motor_table
    assert [table.item(0, c).text() for c in range(6)] == [
        "sample_x", "5", "3 to 8", "0 to 100", "3", "up to 6"]
    assert [card.setting_table.item(0, c).text() for c in range(4)] == [
        "det_gain", "2", "one of 1, 2", "up to 2"]
    assert not panel._permission_container.isHidden()
    assert not panel._can_send_now()
    assert card.revoke_btn.isHidden() and not card.approve_btn.isHidden()


def test_approve_then_grant_docks_the_card_with_usage_and_revoke(panel):
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    card = _card(panel)
    card.approve_btn.click()
    assert panel.agent.work_answers == [("r1", True, "")]
    assert card.state == "approved" and "r1" in panel._work_cards
    card.approve_btn.click()  # a second press does nothing
    assert len(panel.agent.work_answers) == 1

    grant = panel.agent.approve_with_grant()
    assert panel._active_work_card is card and panel._work_cards == {}
    assert card.state == "active" and not card.revoke_btn.isHidden()
    assert card.details.isHidden() and not panel._permission_container.isHidden()
    assert card.status_label.text() == (
        "Approved work in force: 0 of 6 moves, 0 of 2 changes, 0 of 1 runs, 20 min left")

    from lightfall.agents.work_grant import Covered

    grant.consume(Covered("move", "sample_x"))
    panel.agent.grant_changed.emit(grant)
    assert "1 of 6 moves" in card.status_label.text()

    card.details_btn.click()
    assert not card.details.isHidden()

    card.revoke_btn.click()
    assert panel.agent.ended == ["revoked by the user"]
    assert card.state == "ended" and panel._active_work_card is None
    assert card.status_label.text() == (
        "Approved work: 1 of 6 moves, 0 of 2 changes, 0 of 1 runs. "
        "Ended: revoked by the user")
    assert card.revoke_btn.isHidden()
    assert panel._chat_layout.indexOf(card) >= 0  # filed in the chat as the record
    assert panel._permission_container.isHidden()
    assert "Approved work ended: revoked by the user" in _text(panel)


def test_decline_asks_for_a_reason_then_sends_it(panel):
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    card = _card(panel)
    card.decline_btn.click()
    assert panel.agent.work_answers == [] and not card.reason_edit.isHidden()
    card.reason_edit.setText("  range too wide ")
    card.decline_btn.click()
    assert panel.agent.work_answers == [("r1", False, "range too wide")]
    assert panel._work_cards == {} and panel._permission_container.isHidden()
    assert "Declined work: Align &lt;sample&gt; (range too wide)" in _text(panel)


def test_turn_end_withdraws_unanswered_cards_but_files_the_approved_one(panel):
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    panel.agent.complete()
    assert panel._work_cards == {} and panel._permission_container.isHidden()

    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r2", VIEW)
    card = _card(panel)
    card.approve_btn.click()
    panel.agent.approve_with_grant()
    panel.agent.end_work_grant("the turn finished")
    panel.agent.complete()
    assert card.state == "ended" and panel._chat_layout.indexOf(card) >= 0
    assert "Ended: the turn finished" in card.status_label.text()


def test_stop_now_ends_the_grant_and_expiry_is_reported(panel):
    panel._engine = lambda: None
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    card = _card(panel)
    card.approve_btn.click()
    grant = panel.agent.approve_with_grant()
    grant.started -= 20 * 60 + 1
    card.refresh()  # the card's own clock notices first
    assert panel.agent.ended == ["its time limit passed"] and card.state == "ended"

    panel.agent.work_approval_requested.emit("r2", VIEW)
    card = _card(panel)
    card.approve_btn.click()
    panel.agent.approve_with_grant()
    panel._stop_now()
    assert panel.agent.ended[-1] == "Stop now was pressed" and card.state == "ended"


def test_expired_proposal_and_reset_remove_cards(panel):
    panel.submit_user_prompt("align")
    panel.agent.work_approval_requested.emit("r1", VIEW)
    panel.agent.permission_expired.emit("r1")
    assert panel._work_cards == {} and "Work proposal expired unanswered" in _text(panel)
    panel.agent.work_approval_requested.emit("r2", VIEW)
    _card(panel).approve_btn.click()
    panel.agent.approve_with_grant()
    panel._on_reset_conversation()
    assert panel._work_cards == {} and panel._active_work_card is None


def test_per_call_card_says_why_it_is_outside_the_approved_work(panel):

    class Manager:
        def grant_note(self, request_id):
            return "sample_x target 12, approved up to 8" if request_id == "p1" else ""

    panel.agent.permission_manager = Manager()
    panel.submit_user_prompt("align")
    panel.agent.permission_requested.emit("p1", "mcp__device_tools__lightfall_move_motor",
                                          {"name": "sample_x", "position": 12})
    panel.agent.permission_requested.emit("p2", "Bash", {"command": "ls"})
    first, second = (panel._pending_permission_widgets[k] for k in ("p1", "p2"))
    assert first.note_label.text() == (
        "Outside the approved work: sample_x target 12, approved up to 8. "
        "Allowing it does not widen the approval.")
    assert second.note_label is None
    assert PermissionRequestWidget("x", "Bash", {}).note_label is None


def test_agents_without_the_work_signals_still_build(w):  # noqa: F811
    assert w._work_cards == {} and w._active_work_card is None
    assert isinstance(WorkProposalWidget("r", VIEW), WorkProposalWidget)
