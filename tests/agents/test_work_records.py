"""Logbook entries for approved work: one on approval, one on its end; never fatal."""
from __future__ import annotations

from lightfall.agents import work_records
from lightfall.agents.work_grant import Covered, Envelope, Grant

RAW = {
    "motors": [{"name": "sample_x", "min": 3.0, "max": 8.0, "max_moves": 6}],
    "settings": [{"name": "det_gain", "values": [1, 2], "max_sets": 2}],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "max_minutes": 20,
}
VIEW = {"summary": "Centre the sample.", "steps": ["Step across", "Scan"],
        "agent": "Assistant", "motors": [{"name": "sample_x", "now": 5.0}],
        "warnings": ["sample_x: the range comes close to a limit"]}


class Client:
    def __init__(self, fail=False):
        self.fail = fail
        self.entries = []

    def get_or_create_logbook(self, user_id):
        if self.fail:
            raise RuntimeError("logbook down")
        return f"book-{user_id}"

    def create_entry(self, logbook_id, *, title=None, tags=None):
        self.entries.append({"book": logbook_id, "title": title, "tags": tags})
        return f"e{len(self.entries)}"

    def add_fragment(self, entry_id, *, content=""):
        self.entries[-1]["content"] = content


def _grant():
    return Grant(Envelope.from_dict(RAW), title="Align sample", view=VIEW)


def test_approved_entry_has_steps_and_the_resolved_envelope():
    client = Client()
    assert work_records.log_approved(_grant(), client=client, user_id="ron") == "e1"
    [entry] = client.entries
    assert entry["book"] == "book-ron" and entry["tags"] == ["assistant", "approved-work"]
    assert entry["title"] == "Assistant work approved: Align sample"
    text = entry["content"]
    assert "**Assistant** was approved" in text and "Centre the sample." in text
    assert "1. Step across\n2. Scan" in text
    assert "- motor `sample_x`: 3 to 8, up to 6 moves (at 5 when approved)" in text
    assert "- setting `det_gain`:" in text and "up to 2 changes" in text
    assert "- plan `scan`: up to 1 runs" in text and "- time limit: 20 min" in text
    assert "- warning shown: sample_x: the range comes close to a limit" in text


def test_ended_entry_has_usage_and_the_reason():
    client = Client()
    grant = _grant()
    grant.consume(Covered("move", "sample_x"))
    grant.consume(Covered("move", "sample_x"))
    grant.end("revoked by the user")
    work_records.log_ended(grant, client=client, user_id="ron")
    [entry] = client.entries
    assert entry["title"] == "Assistant work ended: Align sample"
    assert entry["content"] == (
        "Used: 2 of 6 moves, 0 of 2 changes, 0 of 1 runs. Ended: revoked by the user\n"
        "- move `sample_x`: 2")


def test_logbook_trouble_is_swallowed():
    assert work_records.log_approved(_grant(), client=Client(fail=True), user_id="ron") is None
    assert work_records.log_ended(_grant(), client=Client(), user_id="") is None
    assert work_records.log_approved(object(), client=Client(), user_id="ron") is None


def test_agent_records_each_grant_once_at_each_end(monkeypatch):
    from types import SimpleNamespace

    from lightfall.claude.agent import QtClaudeAgent

    calls = []
    monkeypatch.setattr(work_records, "log_approved",
                        lambda grant, agent="": calls.append(("approved", agent)))
    monkeypatch.setattr(work_records, "log_ended", lambda grant: calls.append(("ended",)))
    agent = SimpleNamespace(_recorded_grant=None, _approval_agent_name=lambda: "Assistant")
    record = lambda g: QtClaudeAgent._record_grant(agent, g)  # noqa: E731
    grant = _grant()
    record(None)
    record(grant)
    record(grant)  # a usage update
    grant.end("the turn finished")
    record(grant)
    record(grant)
    stale = _grant()
    stale.end("never recorded as approved")
    record(stale)
    assert calls == [("approved", "Assistant"), ("ended",)]

    def boom(grant, agent=""):
        raise RuntimeError("x")

    monkeypatch.setattr(work_records, "log_approved", boom)
    record(_grant())  # must not raise
