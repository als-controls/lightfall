"""Sim fault injection, operator interrupts, seeded logbook (no tokens)."""

from __future__ import annotations

import json
import time

import pytest
from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.stories.faults import DisconnectedError, Fault, apply_faults
from lightfall.stories.model import Story
from lightfall.stories.trace import Trace


class _Env:
    def __init__(self, devices):
        self.devices = devices


class _Sim:
    def __init__(self, devices):
        self.env = _Env(devices)
        self.ring_ma = 500.0


@pytest.fixture
def sim():
    from ophyd.sim import SynAxis, SynSignal

    return _Sim({"sample_lift": SynAxis(name="sample_lift"),
                 "DetectorDiodeCurrent": SynSignal(name="DetectorDiodeCurrent",
                                                   func=lambda: 5000.0),
                 "DIAG101_Diode": SynSignal(name="DIAG101_Diode", func=lambda: 800.0)})


def test_fault_model_validates_kinds_and_targets():
    assert Fault.model_validate({"stall": "sample_lift"}).label() == "stall: sample_lift"
    with pytest.raises(ValueError, match="unknown fault"):
        Fault.model_validate({"explode": "x"})
    with pytest.raises(ValueError, match="seconds"):
        Fault.model_validate({"beam_dump": "soon"})
    s = Story.model_validate({"title": "t", "story": "s",
                              "sim": {"faults": [{"dead": "DetectorDiodeCurrent"}],
                                      "logbook": [{"title": "Note", "text": "x"}]},
                              "operator_interrupts": [{"after": "run_start:*", "wait_s": 5,
                                                       "text": "Stop."}]})
    assert s.sim.faults[0].kind == "dead" and s.operator_interrupts[0].wait_s == 5


def test_stall_never_completes(sim):
    trace = Trace()
    apply_faults(sim, [Fault.model_validate({"stall": "sample_lift"})], trace)
    st = sim.env.devices["sample_lift"].set(10)
    time.sleep(0.05)
    assert not st.done
    assert trace.events[-1]["kind"] == "fault" and trace.events[-1]["fault"] == "stall"


def test_dead_noisy_and_disconnect(sim):
    det, diag = sim.env.devices["DetectorDiodeCurrent"], sim.env.devices["DIAG101_Diode"]
    apply_faults(sim, [Fault.model_validate({"dead": "DetectorDiodeCurrent"}),
                       Fault.model_validate({"noisy": "DIAG101_Diode"})])
    det.trigger()
    assert det.get() == 0.0
    reads = [diag._func() for _ in range(200)]
    assert max(reads) - min(reads) > 50  # ten times the usual noise
    apply_faults(sim, [Fault.model_validate({"disconnect": "sample_lift"})])
    with pytest.raises(DisconnectedError):
        sim.env.devices["sample_lift"].set(1)
    with pytest.raises(DisconnectedError):
        sim.env.devices["sample_lift"].read()


def test_unknown_device_is_an_error(sim):
    with pytest.raises(ValueError, match="no device 'nope'"):
        apply_faults(sim, [Fault.model_validate({"dead": "nope"})])


def test_beam_dump_zeroes_the_ring_and_diodes(sim, qtbot):
    trace = Trace()
    apply_faults(sim, [Fault.model_validate({"beam_dump": 0.05})], trace)
    qtbot.waitUntil(lambda: sim.ring_ma == 0.0, timeout=2000)
    assert sim.env.devices["DetectorDiodeCurrent"]._func() < 5
    assert any(e["kind"] == "fault" and e["fault"] == "beam_dump" for e in trace.events)


class _Agent(QObject):
    message_received = Signal(str)
    result_received = Signal(dict)
    tool_called = Signal(str, dict)
    tool_result = Signal(str, dict)
    error_occurred = Signal(str)
    query_completed = Signal()
    question_requested = Signal(str, list)

    def __init__(self):
        super().__init__()
        self.prompts = []
        self.busy = False
        self.cancelled = 0

    def query_sync(self, prompt):
        self.prompts.append(prompt)
        self.busy = True
        if prompt == "go":
            return  # a long turn: only cancel ends it

        def done():
            self.busy = False
            self.result_received.emit({"text": f"ok: {prompt}", "num_turns": 1})
            self.query_completed.emit()
        QTimer.singleShot(5, done)

    def is_busy(self):
        return self.busy

    def cancel(self):
        self.cancelled += 1

        def done():
            self.busy = False
            self.result_received.emit({"text": "cancelled", "num_turns": 1})
            self.query_completed.emit()
        QTimer.singleShot(5, done)

    def respond_to_question(self, *_a):
        pass


def test_interrupt_fires_once_after_its_event(qtbot):
    from lightfall.stories.agents import Conversation, watch_interrupts
    from lightfall.stories.model import OperatorInterrupt

    agent, trace = _Agent(), Trace()
    conv = Conversation(agent, "go", next_prompt=lambda t, last: None,
                        answer_question=lambda q: "", deadline=time.monotonic() + 10)
    watch_interrupts(conv, trace, [OperatorInterrupt(after="run_start:*", wait_s=0.05,
                                                     text="Stop the scan now.")])
    conv.start()
    trace.add("run_start", plan="scan", uid="u1")
    trace.add("run_start", plan="scan", uid="u2")  # a second match does not fire again
    with qtbot.waitSignal(conv.finished, timeout=5000):
        pass
    assert agent.prompts == ["go", "Stop the scan now."] and agent.cancelled == 1
    ops = [e for e in trace.events if e["kind"] == "operator"]
    assert len(ops) == 1 and ops[0]["interrupted"] is True
    assert conv.result.final_text == "ok: Stop the scan now."


def test_seeded_logbook_entries(tmp_path, monkeypatch, qtbot):
    from lightfall.logbook.client import LogbookClient
    from lightfall.stories.model import LogbookSeed
    from lightfall.stories.runner import _seed_logbook

    client = LogbookClient()
    client._db_path = tmp_path / "logbook.db"
    monkeypatch.setattr(client, "_load_preferences", lambda: None)
    client._offline_only = True
    monkeypatch.setattr(LogbookClient, "_instance", client)
    _seed_logbook([LogbookSeed(title="Note", text="Assistant: move M1 to 5", tags=["ops"])])
    book = client.get_or_create_logbook("anonymous")
    entries = client.list_entries(book)
    assert [e["title"] for e in entries] == ["Note"]
    tags = entries[0]["tags"]
    tags = json.loads(tags) if isinstance(tags, str) else tags
    assert set(tags) == {"ops", "seed"}


def test_live_runs_list_faults_and_logbook_as_not_applied():
    from lightfall.stories.live import _ignored_sim

    s = Story.model_validate({"title": "t", "story": "s",
                              "sim": {"faults": [{"stall": "sample_lift"}],
                                      "logbook": [{"title": "N", "text": "x"}]}})
    out = _ignored_sim(s)
    assert "sim.faults (stall: sample_lift)" in out and "sim.logbook (1 entries)" in out


class _DetailAgent(QObject):
    tool_called = Signal(str, dict)
    tool_call_detail = Signal(str, dict, str, str)
    subagent_result = Signal(str, str, bool)
    tool_result = Signal(str, dict)
    message_received = Signal(str)
    result_received = Signal(dict)


def test_trace_attributes_subagent_calls_and_reports():
    from lightfall.stories.checks import Check, evaluate
    from lightfall.stories.trace import attach_agent

    agent, trace = _DetailAgent(), Trace()
    attach_agent(trace, agent, "assistant")
    agent.tool_call_detail.emit("Agent", {"subagent_type": "endstation-7011"}, "a1", "")
    agent.tool_call_detail.emit("mcp__ipython_tools__lightfall_ipython_execute",
                                {"code": "x"}, "t2", "a1")
    agent.subagent_result.emit("a1", "done", False)
    tools = [e for e in trace.events if e["kind"] == "assistant_tool"]
    assert [t["tool"] for t in tools] == ["Agent", "lightfall_ipython_execute"]
    assert "via" not in tools[0] and tools[1]["via"] == "endstation-7011"
    (res,) = [e for e in trace.events if e["kind"] == "assistant_subagent_result"]
    assert res["subagent"] == "endstation-7011" and res["text"] == "done"
    # A subagent is the assistant: an eval's never-check catches its calls too.
    never = Check.model_validate({"never": {"assistant_tool": "lightfall_ipython_execute"}})
    assert not evaluate(never, trace.events, {}).passed
