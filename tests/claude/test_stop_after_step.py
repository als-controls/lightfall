"""Stop after this step (soft) and stop now (hard) in the assistant panel."""
from __future__ import annotations

import asyncio

from PySide6.QtWidgets import QLabel, QPushButton

from lightfall.claude.permission_manager import STOP_AFTER_STEP_MESSAGE, PermissionManager
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture


class FakeEngine:
    def __init__(self, state="RUNNING"):
        self.state_name = state
        self.calls = []

    def pause(self, defer=False):
        self.calls.append(("pause", defer))
        self.state_name = "PAUSED"

    def resume(self):
        self.calls.append(("resume",))
        self.state_name = "RUNNING"

    def abort(self, reason=""):
        self.calls.append(("abort", reason))
        self.state_name = "IDLE"
        return True


def _busy(w, engine=None, enforce=True):  # noqa: F811
    w._engine = lambda: engine
    w.agent.stop_requests = 0

    def request():
        w.agent.stop_requests += 1
        return enforce

    w.agent.request_stop_after_step = request
    w.submit_user_prompt("align the sample")
    return w


def _text(w):  # noqa: F811
    return " | ".join(lbl.text() for lbl in w.findChildren(QLabel))


def _menu(w):  # noqa: F811
    w._build_stop_menu()
    return {a.text(): a for a in w._stop_menu.actions()}


# --- the refusal flag ---------------------------------------------------------

def test_flag_refuses_new_tool_calls_until_cleared():
    pm = PermissionManager()
    pm.set_auto_approved({"mcp__x__move"})
    assert asyncio.run(pm.request_permission("mcp__x__move", {})) == (True, "")
    pm.request_stop_after_step()
    assert asyncio.run(pm.request_permission("mcp__x__move", {})) == (
        False, STOP_AFTER_STEP_MESSAGE)
    pm.clear_stop_after_step()
    assert asyncio.run(pm.request_permission("mcp__x__move", {})) == (True, "")


def test_hook_and_callback_deny_every_tool_even_without_approvals():
    from lightfall.agents.backends.claude_code.permissions import (
        create_can_use_tool_callback,
        create_pre_tool_use_hook,
    )

    pm = PermissionManager()
    hook = create_pre_tool_use_hook(pm, require_approval=False)
    can_use = create_can_use_tool_callback(pm, require_approval=False)
    call = {"tool_name": "mcp__x__move", "tool_input": {}}
    assert asyncio.run(hook(call, "id", None)) == {}

    pm.request_stop_after_step()
    out = asyncio.run(hook(call, "id", None))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == STOP_AFTER_STEP_MESSAGE
    asked = asyncio.run(hook({"tool_name": "AskUserQuestion", "tool_input": {}}, "id", None))
    assert asked["hookSpecificOutput"]["permissionDecision"] == "deny"
    denied = asyncio.run(can_use("mcp__x__move", {}, None))
    assert denied.message == STOP_AFTER_STEP_MESSAGE


def test_a_waiting_approval_is_refused_by_the_stop():
    pm = PermissionManager()

    async def run():
        task = asyncio.ensure_future(pm.request_permission("mcp__x__move", {}))
        await asyncio.sleep(0.05)
        pm.request_stop_after_step()
        return await asyncio.wait_for(task, 2)

    assert asyncio.run(run()) == (False, STOP_AFTER_STEP_MESSAGE)


# --- the panel ----------------------------------------------------------------

def test_stop_menu_shows_only_while_busy(w):  # noqa: F811
    assert w.stop_menu_button.isHidden()
    _busy(w)
    assert not w.stop_menu_button.isHidden()
    w.agent.complete()
    assert w.stop_menu_button.isHidden()


def test_soft_stop_refuses_tools_and_defers_a_pause(w):  # noqa: F811
    engine = FakeEngine("RUNNING")
    _busy(w, engine)
    _menu(w)["Stop after this step"].trigger()
    assert w.agent.stop_requests == 1
    assert engine.calls == [("pause", True)]  # deferred: the current point finishes
    assert w._is_busy  # the turn is not cancelled
    assert "Stopping after this step" in _text(w) and "next checkpoint" in _text(w)
    assert not _menu(w)["Stop after this step"].isEnabled()


def test_soft_stop_without_a_plan_only_refuses_tools(w):  # noqa: F811
    engine = FakeEngine("IDLE")
    _busy(w, engine)
    w._stop_after_step()
    assert w.agent.stop_requests == 1 and engine.calls == []
    assert "next checkpoint" not in _text(w)
    w.agent.complete()
    assert "PLAN PAUSED" not in _text(w)


def test_paused_plan_card_resumes_or_aborts(w):  # noqa: F811
    engine = FakeEngine("RUNNING")
    _busy(w, engine)
    w._stop_after_step()
    w.agent.complete()
    assert "PLAN PAUSED" in _text(w)
    buttons = {b.text(): b for b in w.findChildren(QPushButton)}
    buttons["Resume plan"].click()
    assert engine.calls[-1] == ("resume",)
    assert not buttons["Resume plan"].isEnabled() and not buttons["Abort plan"].isEnabled()
    assert "Plan resumed." in _text(w)


def test_paused_plan_card_abort(w):  # noqa: F811
    engine = FakeEngine("RUNNING")
    _busy(w, engine)
    w._stop_after_step()
    w.agent.complete()
    {b.text(): b for b in w.findChildren(QPushButton)}["Abort plan"].click()
    assert engine.calls[-1][0] == "abort" and "Plan aborted." in _text(w)


def test_stop_now_aborts_the_plan_and_cancels_the_turn(w):  # noqa: F811
    engine = FakeEngine("RUNNING")
    _busy(w, engine)
    menu = _menu(w)
    assert "Stop now and abort the plan" in menu
    menu["Stop now and abort the plan"].trigger()
    assert engine.calls and engine.calls[0][0] == "abort"
    assert not w.input_field.isEnabled()  # cancel settling
    w.agent.settle_cancel()
    assert not w._is_busy and "Plan aborted" in _text(w)


def test_stop_now_without_a_plan_just_cancels(w):  # noqa: F811
    engine = FakeEngine("IDLE")
    _busy(w, engine)
    menu = _menu(w)
    assert "Stop now" in menu and "Stop now and abort the plan" not in menu
    menu["Stop now"].trigger()
    assert engine.calls == []
    w.agent.settle_cancel()
    assert not w._is_busy


def test_cancel_button_still_leaves_the_plan_alone(w):  # noqa: F811
    engine = FakeEngine("RUNNING")
    _busy(w, engine)
    w.send_button.click()
    assert engine.calls == []


def test_soft_stop_unavailable_says_so(w):  # noqa: F811
    _busy(w, engine=None, enforce=False)
    w._stop_after_step()
    assert "not available" in _text(w) and not w._soft_stop_requested


# --- the agent ----------------------------------------------------------------

def _fake_agent(can_steer):
    from types import SimpleNamespace

    sent = []
    return SimpleNamespace(
        permission_manager=PermissionManager(), can_steer=lambda: can_steer,
        _worker=SimpleNamespace(send_query=sent.append), sent=sent,
    )


def test_agent_stop_also_tells_a_steerable_agent_as_the_operator():
    from lightfall.claude.agent import QtClaudeAgent
    from lightfall.claude.permission_manager import STOP_AFTER_STEP_NOTE

    agent = _fake_agent(can_steer=True)
    assert QtClaudeAgent.request_stop_after_step(agent) is True
    assert agent.permission_manager.stop_after_step_requested
    assert agent.sent == [STOP_AFTER_STEP_NOTE]

    agent = _fake_agent(can_steer=False)
    assert QtClaudeAgent.request_stop_after_step(agent) is True
    assert agent.permission_manager.stop_after_step_requested and agent.sent == []


def test_agent_stop_needs_a_permission_manager():
    from types import SimpleNamespace

    from lightfall.claude.agent import QtClaudeAgent

    assert QtClaudeAgent.request_stop_after_step(SimpleNamespace(permission_manager=None)) is False


# --- whose plan it is ---------------------------------------------------------

class OwnedEngine(FakeEngine):
    def __init__(self, owner, state="RUNNING"):
        super().__init__(state)
        from types import SimpleNamespace

        self._current = SimpleNamespace(submitted_by=owner)

    def get_current_procedure(self):
        return self._current


def test_engine_records_who_submitted_a_plan():
    from lightfall.acquire.engine.base import PrioritizedProcedure
    from lightfall.claude._internal.threading import run_on_main_thread

    assert PrioritizedProcedure(1, None).submitted_by == "operator"
    made = run_on_main_thread(lambda: PrioritizedProcedure(1, None))
    assert made.submitted_by == "assistant"
    assert PrioritizedProcedure(1, None).submitted_by == "operator"


def test_stops_leave_the_operators_plan_running(w):  # noqa: F811
    engine = OwnedEngine("operator")
    _busy(w, engine)
    menu = _menu(w)
    assert "Stop now" in menu and "Stop now and abort the plan" not in menu
    assert "Stop now and abort the running plan" in menu
    menu["Stop after this step"].trigger()
    assert w.agent.stop_requests == 1 and engine.calls == []
    assert "next checkpoint" not in _text(w)
    _menu(w)["Stop now"].trigger()
    assert engine.calls == [] and "keeps running" in _text(w)


def test_operators_plan_can_still_be_aborted_on_purpose(w):  # noqa: F811
    engine = OwnedEngine("operator")
    _busy(w, engine)
    _menu(w)["Stop now and abort the running plan"].trigger()
    assert engine.calls and engine.calls[0][0] == "abort"


def test_assistants_plan_is_paused_and_aborted_as_before(w):  # noqa: F811
    engine = OwnedEngine("assistant")
    _busy(w, engine)
    menu = _menu(w)
    assert "Stop now and abort the plan" in menu
    assert "Stop now and abort the running plan" not in menu
    menu["Stop after this step"].trigger()
    assert engine.calls == [("pause", True)]


def test_paused_card_waits_for_the_checkpoint(w):  # noqa: F811
    class Slow(FakeEngine):
        def pause(self, defer=False):  # asked, but the point is still finishing
            self.calls.append(("pause", defer))

    engine = Slow("RUNNING")
    _busy(w, engine)
    w._stop_after_step()
    w.agent.complete()
    assert "PLAN PAUSED" not in _text(w) and w._pause_watch.isActive()
    engine.state_name = "PAUSED"
    w._check_pause_reached()
    assert "PLAN PAUSED" in _text(w) and not w._pause_watch.isActive()


def test_pause_watch_ends_quietly_if_the_plan_finishes(w):  # noqa: F811
    class Slow(FakeEngine):
        def pause(self, defer=False):
            self.calls.append(("pause", defer))

    engine = Slow("RUNNING")
    _busy(w, engine)
    w._stop_after_step()
    w.agent.complete()
    engine.state_name = "IDLE"
    w._check_pause_reached()
    assert "PLAN PAUSED" not in _text(w) and not w._pause_watch.isActive()
