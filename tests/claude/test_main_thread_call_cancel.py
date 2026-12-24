"""Main-thread tool calls when their agent stops (review #6).

A tool call waiting for the GUI thread used to deadlock against
``QtClaudeAgent.stop()``, which blocks the GUI thread joining the worker: the
GUI froze for 5 s, and the queued call then ran anyway, after the agent had
given up on it. A call that has not started is now cancelled with a definite
"not run" result and can never run later; one that has started is never cut
short.
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QCoreApplication

from lightfall.claude._internal.threading import run_on_main_thread
from lightfall.utils import main_thread_calls as mtc


def _call_from_worker(owner, func, **kw):
    """Run ``run_on_main_thread(func)`` on a thread owned by ``owner``."""
    out: dict = {}

    def body():
        mtc.set_call_owner(owner)
        try:
            out["value"] = run_on_main_thread(func, **kw)
        except RuntimeError as exc:
            out["error"] = str(exc)

    t = threading.Thread(target=body, daemon=True)
    t.start()
    return t, out


def _wait_pending(owner, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if mtc.pending_count(owner):
            return
        time.sleep(0.01)
    raise AssertionError("the call never got queued")


def test_cancelled_call_reports_not_run_and_never_runs(qtbot):
    ran = []
    owner = object()
    t, out = _call_from_worker(owner, lambda: ran.append(1) or "done")
    _wait_pending(owner)  # queued; the GUI thread has not run it

    assert mtc.cancel_pending_calls(owner, "the session was stopped") == 1
    t.join(2)
    assert not t.is_alive()
    assert "not run" in out["error"] and "the session was stopped" in out["error"]

    QCoreApplication.processEvents()  # the queued event is delivered now...
    assert ran == []                  # ...and does nothing


def test_cancel_leaves_other_owners_calls_alone(qtbot):
    ran = []
    mine, theirs = object(), object()
    t, out = _call_from_worker(theirs, lambda: ran.append(1) or "done")
    _wait_pending(theirs)
    assert mtc.cancel_pending_calls(mine, "stopped") == 0
    deadline = time.monotonic() + 2
    while t.is_alive() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert ran == [1] and out["value"] == "done"


def test_timed_out_call_that_never_started_never_runs_later(qtbot):
    ran = []
    owner = object()
    t, out = _call_from_worker(owner, lambda: ran.append(1), timeout=0.2)
    t.join(3)  # the GUI thread is "busy" (we never process events)
    assert "never started" in out["error"]
    QCoreApplication.processEvents()
    assert ran == []


class _ToolBackend:
    """Turn-based backend whose turn makes one GUI-thread tool call."""

    session_stream = False

    def __init__(self):
        self.started = threading.Event()
        self.go = threading.Event()
        self.ran: list[int] = []
        self.result: str | None = None

    async def connect(self):
        pass

    async def run_turn(self, prompt, cancelled, stopping):
        self.started.set()
        self.go.wait(5)  # make the call only once the test stops pumping events
        try:
            self.result = run_on_main_thread(lambda: self.ran.append(1) or "moved")
        except RuntimeError as exc:
            self.result = str(exc)
        if False:
            yield None

    async def interrupt(self):
        pass

    async def set_model(self, model):
        pass

    async def set_effort(self, effort):
        pass

    async def close(self):
        pass


def test_stopping_the_agent_mid_tool_call_does_not_freeze(qtbot, monkeypatch):
    from unittest.mock import MagicMock

    from PySide6.QtWidgets import QWidget

    import lightfall.claude.agent as agent_mod
    from lightfall.agents.worker import AgentWorker
    from lightfall.claude.agent import QtClaudeAgent
    from lightfall.ui.panels.claude.tool_registry import ToolRegistry

    ToolRegistry.reset_instance()
    monkeypatch.setattr(agent_mod, "ClaudeSDKClient", MagicMock())
    backend = _ToolBackend()
    monkeypatch.setattr(
        agent_mod, "PersistentClaudeWorker",
        lambda client, permission_manager=None, parent=None: AgentWorker(
            backend, permission_manager=permission_manager, parent=parent))
    target = QWidget()
    qtbot.addWidget(target)
    agent = QtClaudeAgent(target_window=target, require_approval=False)
    agent.query_sync("move it")
    assert backend.started.wait(3)
    # From here on the GUI thread processes no events until stop() returns.
    backend.go.set()
    _wait_pending(agent._worker)

    t0 = time.monotonic()
    agent.stop(wait_ms=5000)
    assert time.monotonic() - t0 < 2.0, "stop() waited out the deadlock"
    assert "not run" in backend.result
    QCoreApplication.processEvents()
    assert backend.ran == []  # the queued call never runs afterwards
    ToolRegistry.reset_instance()


class _StopOnRegister(set):
    """Registry that runs ``hook(call)`` the instant a call is registered,
    standing in for a stop that lands right then (no timing involved)."""

    def __init__(self, hook):
        super().__init__()
        self.hook = hook

    def add(self, call):
        super().add(call)
        self.hook(call)

    @classmethod
    def install(cls, monkeypatch, hook):
        # add() runs under the registry lock; a real stop takes that lock only
        # after registration, so let the hook re-enter it.
        monkeypatch.setattr(mtc, "_lock", threading.RLock())
        monkeypatch.setattr(mtc, "_pending", cls(hook))


def test_stop_at_registration_wakes_the_caller(qtbot, monkeypatch):
    # The call used to be registered before its cancel handler was set: a stop
    # in between cancelled it with nobody to notify, and the caller sat out
    # its whole timeout, then was told the call "is still running".
    owner = object()
    _StopOnRegister.install(
        monkeypatch, lambda call: mtc.cancel_pending_calls(owner, "the session was stopped"))
    ran = []
    t, out = _call_from_worker(owner, lambda: ran.append(1), timeout=3)
    t.join(5)
    assert not t.is_alive()
    assert "not run" in out["error"] and "the session was stopped" in out["error"]
    assert "still running" not in out["error"]
    QCoreApplication.processEvents()
    assert ran == []


def test_timeout_after_a_stop_cancelled_the_call_reports_not_run(qtbot, monkeypatch):
    # A stop has cancelled the call but its wake-up has not arrived when the
    # wait times out. The call never ran: it must not be reported as still
    # running, and nothing may be interrupted.
    from lightfall.utils import main_thread_interrupt as mti

    owner = object()
    _StopOnRegister.install(monkeypatch, lambda call: call.cancel("the session was stopped"))
    interrupts = []
    monkeypatch.setattr(mti, "interrupt_main_thread",
                        lambda *a, **k: interrupts.append(a))
    ran = []
    t, out = _call_from_worker(owner, lambda: ran.append(1),
                               timeout=0.2, interrupt_on_timeout=True)
    t.join(5)
    assert not t.is_alive()
    assert "not run" in out["error"] and "the session was stopped" in out["error"]
    assert "still running" not in out["error"]
    assert interrupts == []
    QCoreApplication.processEvents()
    assert ran == []
