"""Agent tools refuse plan submission (SCAN_RUN) and console code (DEVICE_CONTROL) for a
session without those permissions; the engine refuses agent-submitted plans in warn mode."""

from __future__ import annotations

import asyncio
import json

import pytest

from lightfall.acquire.engine.mock import MockEngine
from lightfall.auth import engine_guard
from lightfall.auth.policy import Role
from lightfall.auth.session import Session, SessionManager, User
from lightfall.plugins.agents.checkpoint_tools import CheckpointToolsAgent
from lightfall.plugins.agents.ipython_tools import IPythonToolsAgent
from lightfall.plugins.agents.plan_tools import PlanToolsAgent


@pytest.fixture
def guest():
    SessionManager.reset()
    yield SessionManager.get_instance()  # nobody signed in: view permissions only
    SessionManager.reset()


def _tool(agent, name):
    return next(t for t in agent.create_tools() if getattr(t, "name", None) == name)


def _call(agent, name, args):
    return asyncio.run(_tool(agent, name).handler(args))


def _text(result) -> str:
    return result["content"][0]["text"]


@pytest.mark.parametrize("agent, name, args, needs", [
    (PlanToolsAgent, "lightfall_run_plan", {"plan_name": "scan", "reason": "x"}, "SCAN_RUN"),
    (PlanToolsAgent, "lightfall_run_plan_code",
     {"code": "def plan():\n    yield from []", "reason": "x"}, "SCAN_RUN"),
    (CheckpointToolsAgent, "lightfall_restore_checkpoint", {"checkpoint_id": "c1"}, "SCAN_RUN"),
    (IPythonToolsAgent, "lightfall_ipython_execute", {"code": "1"}, "DEVICE_CONTROL"),
    (IPythonToolsAgent, "lightfall_ipython_push_variable",
     {"name": "a", "value_code": "1"}, "DEVICE_CONTROL"),
])
def test_tool_refuses_without_permission(guest, agent, name, args, needs):
    result = _call(agent(), name, args)
    assert result.get("is_error") is True
    assert needs in _text(result) and "Permission denied" in _text(result)


def test_signed_in_user_gets_past_the_check(guest):
    guest.attach_session(Session(user=User(username="ada", roles={Role.USER})))
    result = _call(PlanToolsAgent(), "lightfall_run_plan", {"plan_name": "no-such-plan",
                                                            "reason": "x"})
    assert "not found" in json.loads(_text(result))["error"]


def test_engine_refuses_agent_plans_even_in_warn_mode(guest, monkeypatch, qtbot):
    monkeypatch.setattr(engine_guard, "permission_mode", lambda: "warn")
    engine = MockEngine()
    engine_guard.install(engine)
    with pytest.raises(PermissionError):
        engine.submit("p", name="scan", skip_pre_submit=True, checkpoint_source="agent")
    # GUI submissions keep warn-mode behaviour: the plan is queued with a warning.
    assert engine.submit("p", name="scan", skip_pre_submit=True) is not None
