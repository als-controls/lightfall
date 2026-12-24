"""AgentWorker before connect() finishes: queued prompts, cancel, connect failure.

Review #5: the agent used to spin a nested event loop until the worker
connected, so Cancel did nothing, a second send started a second worker, and
a connect failure was reported three times.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from lightfall.agents.backend import PromptAcceptedEvent, TurnResultEvent, TurnStartedEvent
from lightfall.agents.worker import AgentWorker


class _GatedBackend:
    """connect() waits for ``gate``; then each sent prompt gets a short turn."""

    def __init__(self, session_stream: bool, fail: str | None = None):
        self.session_stream = session_stream
        self.gate = threading.Event()
        self.fail = fail
        self.sent: list[str] = []
        self._q: asyncio.Queue | None = None

    async def connect(self):
        while not self.gate.is_set():
            await asyncio.sleep(0.01)
        if self.fail:
            raise RuntimeError(self.fail)
        self._q = asyncio.Queue()

    async def send(self, prompt):
        self.sent.append(prompt)
        for ev in (TurnStartedEvent(), PromptAcceptedEvent(),
                   TurnResultEvent({"origin": "", "cancelled": False})):
            self._q.put_nowait(ev)

    async def events(self, stopping):
        while not stopping():
            try:
                ev = await asyncio.wait_for(self._q.get(), 0.05)
            except TimeoutError:
                continue
            yield ev

    async def query(self, prompt):  # turn-based backends
        self.sent.append(prompt)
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


@pytest.fixture
def started(qtbot):
    workers = []

    def start(backend):
        w = AgentWorker(backend)
        w.start()
        workers.append(w)
        return w

    yield start
    for w in workers:
        w.backend.gate.set()
        w.stop()
        assert w.wait(3000)


def test_prompt_sent_while_connecting_is_sent_once_connected(qtbot, started):
    b = _GatedBackend(session_stream=True)
    w = started(b)
    w.send_query("hi")
    assert w.is_processing  # busy from the moment it is queued
    with qtbot.waitSignal(w.query_completed, timeout=3000):
        b.gate.set()
    assert b.sent == ["hi"]


@pytest.mark.parametrize("session_stream", [True, False])
def test_cancel_while_connecting_drops_the_unsent_prompt(qtbot, started, session_stream):
    b = _GatedBackend(session_stream=session_stream)
    w = started(b)
    w.send_query("hi")
    with qtbot.waitSignal(w.query_cancelled, timeout=1000):
        assert w.cancel_current_query() is True
    assert not w.is_processing
    assert w._query_queue.empty()
    with qtbot.waitSignal(w.connected, timeout=3000):
        b.gate.set()
    qtbot.wait(300)
    assert b.sent == []  # never reached the backend


def test_connect_failure_is_reported_once_and_clears_the_queue(qtbot, started):
    b = _GatedBackend(session_stream=True, fail="no CLI")
    w = started(b)
    errors: list[str] = []
    w.error_occurred.connect(errors.append)
    w.send_query("hi")
    b.gate.set()
    assert w.wait(3000)
    qtbot.wait(50)
    assert len(errors) == 1 and "no CLI" in errors[0]
    assert not w.is_processing
    assert w._query_queue.empty()


def test_connect_that_never_finishes_ends_with_one_clear_error(qtbot, started, monkeypatch):
    # Nothing else bounds the connect as a whole, so a hung backend would
    # leave the worker (and the tab reusing it) stuck forever.
    import lightfall.agents.worker as worker_mod

    monkeypatch.setattr(worker_mod, "CONNECT_TIMEOUT_S", 0.3)
    backend = _GatedBackend(session_stream=True)  # gate never opens
    w = started(backend)
    errors: list[str] = []
    w.error_occurred.connect(errors.append)
    w.send_query("hello")
    qtbot.waitUntil(w.isFinished, timeout=5000)
    qtbot.wait(50)
    assert len(errors) == 1, errors
    assert "did not connect within" in errors[0]
    assert "Traceback" not in errors[0]
    assert backend.sent == [] and not w.is_processing
