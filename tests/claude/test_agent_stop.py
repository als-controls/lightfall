"""QtClaudeAgent.stop() must not force-terminate an unresponsive worker.

``QThread.terminate()`` on a thread executing Python corrupts the interpreter
heap and crashes the process (0xC0000005). A worker that ignores ``stop()``
must be abandoned, not killed.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from loguru import logger

from lightfall.claude.agent import QtClaudeAgent


def test_stop_abandons_unresponsive_worker_without_terminate() -> None:
    terminate_calls: list[bool] = []
    fake_worker = SimpleNamespace(
        isRunning=lambda: True,
        stop=lambda: None,
        wait=lambda ms=0: False,  # never stops within the timeout
        terminate=lambda: terminate_calls.append(True),
    )
    fake_self = SimpleNamespace(
        _worker=fake_worker,
        _is_connected=True,
        _session_plugin_dir=Path("does-not-exist-xyz"),
    )

    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        # Call the real production method against a lightweight stand-in self;
        # stop() only touches the three attributes above.
        QtClaudeAgent.stop(fake_self)  # type: ignore[arg-type]
    finally:
        logger.remove(sink_id)

    assert terminate_calls == []
    assert fake_self._is_connected is False
    assert any("abandon" in m.lower() for m in messages)


def test_abandoned_worker_outlives_its_agent(qtbot, monkeypatch) -> None:
    # A worker still running after stop() was parented to the agent, so
    # deleting the agent (closing its tab) destroyed a running QThread: qFatal,
    # the whole app aborts. It must be detached and kept until it finishes.
    import threading
    from unittest.mock import MagicMock

    from PySide6.QtCore import QThread
    from PySide6.QtWidgets import QWidget

    import lightfall.claude.agent as agent_mod
    from lightfall.ui.panels.claude.tool_registry import ToolRegistry

    ToolRegistry.reset_instance()
    monkeypatch.setattr(agent_mod, "ClaudeSDKClient", MagicMock())
    target = QWidget()
    qtbot.addWidget(target)
    agent = QtClaudeAgent(target_window=target, require_approval=False)

    release = threading.Event()

    class _StuckWorker(QThread):
        def run(self) -> None:
            release.wait(10)

        def stop(self) -> None:
            pass  # ignores the request, like a worker blocked in a tool

    worker = _StuckWorker(agent)
    agent._worker = worker
    worker.start()
    try:
        agent.stop(wait_ms=50)
        assert worker.parent() is None
        assert worker in agent_mod._abandoned_workers.values()
    finally:
        release.set()
        assert worker.wait(5000)
        qtbot.waitUntil(
            lambda: worker not in agent_mod._abandoned_workers.values(), timeout=2000)
        agent._worker = None  # don't let the agent's __del__ reach a collected worker
        ToolRegistry.reset_instance()


def test_stop_with_an_already_deleted_worker_is_a_no_op() -> None:
    # At interpreter exit the worker's wrapper can be collected before the
    # agent's; the agent's __del__ -> stop() must not touch the dead object.
    import shiboken6
    from PySide6.QtCore import QThread

    worker = QThread()
    shiboken6.delete(worker)
    fake_self = SimpleNamespace(
        _worker=worker,
        _is_connected=True,
        _session_plugin_dir=Path("does-not-exist-xyz"),
    )
    QtClaudeAgent.stop(fake_self)  # type: ignore[arg-type]
    assert fake_self._worker is None
    assert fake_self._is_connected is False
