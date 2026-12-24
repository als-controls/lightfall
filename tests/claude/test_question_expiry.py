"""Question cards are withdrawn when the question ends unanswered (review #12).

Only a timeout used to withdraw the card, and only when approvals were on:
a cancelled wait leaked its entry and left the card up, and in
bypassPermissions mode the expiry signal was never connected at all.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QWidget

from lightfall.claude.permission_manager import PermissionManager

Q = [{"question": "Go?", "header": "H", "multiSelect": False,
      "options": [{"label": "Yes", "description": ""}, {"label": "No", "description": ""}]}]


def _manager():
    pm = PermissionManager(parent=None, permission_mode="default")
    expired: list[str] = []
    asked: list[str] = []
    pm.permission_expired.connect(expired.append)
    pm.question_requested.connect(lambda rid, qs: asked.append(rid))
    return pm, asked, expired


def test_a_cancelled_question_wait_withdraws_its_card(qtbot):
    pm, asked, expired = _manager()

    async def main():
        task = asyncio.ensure_future(pm.request_question(Q))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert expired == asked and len(asked) == 1
    assert not pm._pending_questions and not pm._pending_question_loops


def test_cancel_all_pending_withdraws_question_cards(qtbot):
    pm, asked, expired = _manager()

    async def main():
        task = asyncio.ensure_future(pm.request_question(Q))
        await asyncio.sleep(0.05)
        pm.cancel_all_pending()
        return await task

    assert asyncio.run(main()) == (False, {})
    assert expired == asked and len(asked) == 1


def test_an_answered_question_is_not_reported_expired(qtbot):
    pm, asked, expired = _manager()

    async def main():
        task = asyncio.ensure_future(pm.request_question(Q))
        await asyncio.sleep(0.05)
        pm.respond_to_question(asked[0], {"Go?": "Yes"})
        return await task

    assert asyncio.run(main()) == (True, {"Go?": "Yes"})
    assert expired == []


def test_bypass_mode_agent_forwards_question_expiry(qtbot, monkeypatch):
    import lightfall.claude.agent as agent_mod
    from lightfall.claude.agent import QtClaudeAgent
    from lightfall.ui.panels.claude.tool_registry import ToolRegistry

    ToolRegistry.reset_instance()
    monkeypatch.setattr(agent_mod, "ClaudeSDKClient", MagicMock())
    target = QWidget()
    qtbot.addWidget(target)
    agent = QtClaudeAgent(target_window=target, require_approval=False)
    got: list[str] = []
    agent.permission_expired.connect(got.append)
    agent.permission_manager.permission_expired.emit("q1")
    assert got == ["q1"]
    agent.stop()
    ToolRegistry.reset_instance()


def test_bypass_mode_widget_withdraws_an_expired_question_card(qtbot, monkeypatch):
    from lightfall.agents.backends import info as info_mod
    from lightfall.claude import widget as widget_mod
    from tests.claude.test_submit_user_prompt import FakeAgent, _Info

    monkeypatch.setattr(widget_mod, "QtClaudeAgent", FakeAgent)
    monkeypatch.setattr(info_mod, "backend_info", lambda *a, **k: _Info())
    target = QWidget()
    qtbot.addWidget(target)
    w = widget_mod.ClaudeAssistantWidget(
        target_window=target, require_approval=False,
        spec=SimpleNamespace(name="lightfall", description="d", on_message="queue"))
    qtbot.addWidget(w)
    w.agent.question_requested.emit("q1", Q)
    assert "q1" in w._pending_question_widgets
    w.agent.permission_expired.emit("q1")
    assert "q1" not in w._pending_question_widgets
