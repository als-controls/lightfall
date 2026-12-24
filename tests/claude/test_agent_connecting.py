"""QtClaudeAgent while its worker is still connecting (review #5)."""
from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget

import lightfall.claude.agent as agent_mod
from lightfall.agents.worker import AgentWorker
from lightfall.claude.agent import QtClaudeAgent
from lightfall.ui.panels.claude.tool_registry import ToolRegistry
from tests.agents.test_agent_worker_connecting import _GatedBackend


@pytest.fixture
def env(qtbot, monkeypatch):
    ToolRegistry.reset_instance()
    monkeypatch.setattr(agent_mod, "ClaudeSDKClient", MagicMock())
    target = QWidget()
    qtbot.addWidget(target)
    agent = QtClaudeAgent(target_window=target, require_approval=False)
    created: list[AgentWorker] = []
    state = {"backend": _GatedBackend(session_stream=True)}

    def make_worker(client, permission_manager=None, parent=None):
        w = AgentWorker(state["backend"], permission_manager=permission_manager,
                        parent=parent)
        created.append(w)
        return w

    monkeypatch.setattr(agent_mod, "PersistentClaudeWorker", make_worker)
    yield agent, created, state
    state["backend"].gate.set()
    agent.stop()
    ToolRegistry.reset_instance()


def test_send_returns_at_once_and_a_second_send_reuses_the_worker(qtbot, env):
    agent, created, state = env
    backend = state["backend"]
    # If query_sync waits for the connection, this lets it finish (late).
    QTimer.singleShot(1500, backend.gate.set)
    t0 = time.monotonic()
    agent.query_sync("a")
    assert time.monotonic() - t0 < 1.0, "query_sync blocked until connected"
    assert agent.is_busy()
    agent.query_sync("b")
    assert len(created) == 1
    backend.gate.set()
    qtbot.waitUntil(lambda: backend.sent == ["a", "b"], timeout=5000)


def test_cancel_while_connecting_stops_the_prompt(qtbot, env):
    agent, created, state = env
    backend = state["backend"]
    QTimer.singleShot(1500, backend.gate.set)
    agent.query_sync("a")
    with qtbot.waitSignal(agent.query_cancelled, timeout=1000):
        assert agent.cancel() is True
    assert not agent.is_busy()
    backend.gate.set()
    qtbot.wait(400)
    assert backend.sent == []


def test_connect_error_is_reported_once(qtbot, env):
    agent, created, state = env
    state["backend"] = _GatedBackend(session_stream=True, fail="no CLI")
    errors: list[str] = []
    agent.error_occurred.connect(errors.append)
    QTimer.singleShot(200, state["backend"].gate.set)
    agent.query_sync("a")
    qtbot.waitUntil(lambda: created and created[0].isFinished(), timeout=5000)
    qtbot.wait(100)
    assert len(errors) == 1, errors
    assert not agent.is_busy()


def test_hung_connect_times_out_and_the_next_send_starts_fresh(qtbot, env, monkeypatch):
    import lightfall.agents.worker as worker_mod

    monkeypatch.setattr(worker_mod, "CONNECT_TIMEOUT_S", 0.3)
    agent, created, state = env
    hung = state["backend"]  # its gate never opens
    errors: list[str] = []
    agent.error_occurred.connect(errors.append)
    agent.query_sync("a")
    qtbot.waitUntil(lambda: created[0].isFinished(), timeout=5000)
    qtbot.wait(50)
    assert len(errors) == 1 and "did not connect within" in errors[0]
    assert not agent.is_busy()

    fresh = _GatedBackend(session_stream=True)
    fresh.gate.set()
    state["backend"] = fresh
    agent.query_sync("b")
    assert len(created) == 2  # a new worker, not the timed-out one
    qtbot.waitUntil(lambda: fresh.sent == ["b"], timeout=5000)
    assert hung.sent == []
