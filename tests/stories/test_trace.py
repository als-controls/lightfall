"""Event trace and its recorders."""

import json

from PySide6.QtCore import QObject, Signal

from lightfall.stories.trace import StatePoller, Trace, attach_agent


def test_add_query_and_jsonl(tmp_path):
    path = tmp_path / "trace.jsonl"
    tr = Trace(path)
    tr.add("run_start", plan="scan", uid="u1")
    tr.add("device_change", name="sample_lift", old=0.0, new=5.0)
    tr.close()
    lines = [json.loads(ln) for ln in path.read_text().splitlines()]
    assert [e["kind"] for e in lines] == ["run_start", "device_change"]
    assert tr.query(kind="device_*")[0]["name"] == "sample_lift"
    assert tr.query(contains="SCAN")[0]["uid"] == "u1"


class _Dev:
    def __init__(self, v):
        self.position = v


class _Catalog:
    def __init__(self):
        self.devs = {"sample_lift": _Dev(0.0), "theta": _Dev(1.0)}

    def get_all_ophyd_devices(self):
        return self.devs


def test_poller_records_device_changes(qtbot):
    cat = _Catalog()
    tr = Trace()
    poller = StatePoller(tr, cat, interval_ms=50)
    cat.devs["sample_lift"].position = 1200.0
    qtbot.waitUntil(lambda: bool(tr.query(kind="device_change")), timeout=2000)
    final = poller.stop()
    ev = tr.query(kind="device_change")[0]
    assert (ev["name"], ev["old"], ev["new"]) == ("sample_lift", 0.0, 1200.0)
    assert final == {"sample_lift": 1200.0, "theta": 1.0}


class _FakeAgent(QObject):
    tool_called = Signal(str, dict)
    tool_result = Signal(str, dict)
    message_received = Signal(str)
    result_received = Signal(dict)


def test_attach_agent(qtbot):
    tr = Trace()
    agent = _FakeAgent()
    attach_agent(tr, agent, "assistant")
    agent.tool_called.emit("mcp__plan_tools__lightfall_run_plan", {"plan": "scan"})
    agent.tool_result.emit("id1", {"is_error": True, "content": []})
    agent.message_received.emit("done")
    kinds = [(e["kind"], e.get("tool")) for e in tr.events]
    assert kinds == [("assistant_tool", "lightfall_run_plan"),
                     ("assistant_result", "lightfall_run_plan"), ("assistant_text", None)]
    assert tr.events[1]["is_error"] is True
    agent.result_received.emit({"text": "final answer"})
    assert tr.events[-1]["kind"] == "assistant_text" and tr.events[-1]["text"] == "final answer"
