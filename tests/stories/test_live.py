"""LiveStoryRun: the live state machine with fake agents and a stub host (no tokens, no
pumping)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.stories import agents as story_agents
from lightfall.stories import live
from lightfall.stories.agents import Conversation

STORY = """title: Move a thing
story: Set sample_lift to 5.
expect:
  - sample_lift ends at 5.
checks:
  - device: {sample_lift: {near: 5, tol: 0.1}}
  - device_truth: {sample_lift: reflection_lift}
sim: {seed: a, set: {sample_lift: 1}}
"""

VERDICT = json.dumps({"verdicts": [{"expect": "sample_lift ends at 5.", "verdict": "pass",
                                    "evidence": ["read_device sample_lift = 5"],
                                    "reasoning": "it is 5"}]})


class Agent(QObject):
    message_received = Signal(str)
    result_received = Signal(dict)
    tool_called = Signal(str, dict)
    tool_result = Signal(str, dict)
    error_occurred = Signal(str)
    query_completed = Signal()
    question_requested = Signal(str, list)

    def __init__(self, text: str, on_query=None, hang: bool = False):
        super().__init__()
        self.text, self.on_query, self.hang = text, on_query, hang
        self.cancelled = self.stopped = False

    def query_sync(self, prompt):
        if self.on_query:
            self.on_query()
        if self.hang:
            return

        def done():
            self.result_received.emit({"text": self.text, "num_turns": 1,
                                       "total_cost_usd": 0.01})
            self.query_completed.emit()
        QTimer.singleShot(5, done)

    def respond_to_question(self, *_a):
        pass

    def cancel(self):
        self.cancelled = True

    def stop(self, wait_ms=0):
        self.stopped = True


class Motor:
    def __init__(self, v):
        self.position = v


class Host:
    is_sim = False
    env = None
    label = "live app (backend: test)"
    window = None

    def __init__(self):
        self.devs = {"sample_lift": Motor(1.0)}

    def devices(self):
        return self.devs

    def documents(self):
        return []

    def engine(self):
        return object()

    def pump(self, *_a):
        raise AssertionError("a live run must not pump")


@pytest.fixture
def story_file(tmp_path):
    p = tmp_path / "move.story.yaml"
    p.write_text(STORY, encoding="utf-8")
    return p


@pytest.fixture
def wired(monkeypatch, qtbot):
    """Fake agents for the actor and verifier; the actor moves sample_lift to 5."""
    host = Host()
    state = {"actor_hang": False, "actors": []}
    monkeypatch.setattr("lightfall.stories.trace.attach_engine", lambda trace: (lambda: None))
    monkeypatch.setattr(live, "_ACTIVE", None)

    def prepare_actor(story, h, trace, **_k):
        def move():
            h.devs["sample_lift"].position = 5.0
        agent = Agent("Done.\n\nSTEPS:\n- set it\n\nFRICTION:\n- none", on_query=move,
                      hang=state["actor_hang"])
        state["actors"].append(agent)
        conv = Conversation(agent, "act", next_prompt=lambda t, last: None,
                            answer_question=lambda q: "", deadline=time.monotonic() + 30)

        def finalize():
            agent.stop()
            steps, friction, na = story_agents.parse_actor(conv.result.final_text)
            return story_agents.ActorResult(conv.result, steps, friction, na)
        return conv, finalize

    def prepare_verifier(story, h, trace, **_k):
        agent = Agent(VERDICT)
        conv = Conversation(agent, "verify", next_prompt=lambda t, last: None,
                            answer_question=lambda q: "", deadline=time.monotonic() + 30)

        def finalize():
            return story_agents.parse_verdicts(conv.result.final_text, story.expect), conv.result
        return conv, finalize

    monkeypatch.setattr(story_agents, "prepare_actor", prepare_actor)
    monkeypatch.setattr(story_agents, "prepare_verifier", prepare_verifier)
    return host, state


def _run(story_file, tmp_path, host, **kw):
    return live.LiveStoryRun(story_file, results_root=tmp_path / "results", host=host,
                             checkpoint=False, **kw)


def test_full_pass_through_every_stage(story_file, tmp_path, wired, qtbot):
    host, _ = wired
    run = _run(story_file, tmp_path, host)
    stages = []
    run.stage_changed.connect(stages.append)
    with qtbot.waitSignal(run.all_finished, timeout=15000) as sig:
        run.start()
    summary = sig.args[0]
    assert stages == ["prepare", "act", "settle", "check", "verify", "finish", "done"]
    assert summary["passed"] == 1 and live.active_run() is None
    r = run.results[0]
    assert r["outcome"] == "passed" and r["live"] is True
    truth = next(c for c in r["checks"] if c["check"].startswith("device_truth"))
    assert truth["applicable"] is False
    report = (Path(summary["dir"]) / "report.md").read_text(encoding="utf-8")
    assert "live app (backend: test)" in report and "N/A" in report
    assert "Not applied in a live run: sim.seed (a), sim.set (sample_lift=1" in report


def test_abort_during_act_stops_the_agent_and_reports(story_file, tmp_path, wired, qtbot):
    host, state = wired
    state["actor_hang"] = True
    run = _run(story_file, tmp_path, host)
    run.stage_changed.connect(lambda s: s == "act" and QTimer.singleShot(50, run.abort))
    with qtbot.waitSignal(run.all_finished, timeout=15000):
        run.start()
    r = run.results[0]
    assert r["outcome"] == "aborted" and state["actors"][0].cancelled
    assert "**Aborted:**" in (run.root / "report.md").read_text(encoding="utf-8")


def test_repeat_restores_between_runs(story_file, tmp_path, wired, qtbot, monkeypatch):
    host, state = wired
    run = _run(story_file, tmp_path, host, repeat=2)
    restores = []
    monkeypatch.setattr(run, "restore_checkpoint", lambda: restores.append(1))
    with qtbot.waitSignal(run.all_finished, timeout=20000) as sig:
        run.start()
    assert sig.args[0]["total"] == 2 and restores == [1] and len(state["actors"]) == 2


def test_only_one_live_run_at_a_time(story_file, tmp_path, wired, qtbot):
    host, state = wired
    state["actor_hang"] = True
    first = _run(story_file, tmp_path, host)
    first.start()
    with pytest.raises(RuntimeError):
        _run(story_file, tmp_path, host).start()
    with qtbot.waitSignal(first.all_finished, timeout=15000):
        first.abort()


def test_provenance_stamps_and_untags(qtbot):
    from lightfall.logbook.client import LogbookClient
    from lightfall.stories.provenance import Provenance

    class Engine:
        def __init__(self):
            self.callables = set()

        def subscribe_kwargs_callable(self, c):
            self.callables.add(c)

        def unsubscribe_kwargs_callable(self, c):
            self.callables.discard(c)

    engine, client = Engine(), LogbookClient.get_instance()
    p = Provenance("T", "f.story.yaml", "r1")
    p.start(engine)
    assert [c() for c in engine.callables] == [{"story": {"title": "T", "file": "f.story.yaml",
                                                          "run_id": "r1"}}]
    assert client._extra_tags == ["story"]
    p.stop()
    p.stop()
    assert not engine.callables and client._extra_tags == []


def test_logbook_entries_get_extra_tags_until_cleared(tmp_path, monkeypatch, qtbot):
    import json as _json

    from lightfall.logbook.client import LogbookClient

    client = LogbookClient()
    client._db_path = tmp_path / "logbook.db"
    monkeypatch.setattr(client, "_load_preferences", lambda: None)
    client._offline_only = True
    client.init()
    book = client.get_or_create_logbook("tester")
    client.set_extra_tags(["story"])
    tagged = client.create_entry(book, title="during", tags=["note", "story"])
    client.set_extra_tags(None)
    plain = client.create_entry(book, title="after")

    def tags(eid):
        row = client._db.execute("SELECT tags FROM entry WHERE id = ?", (eid,)).fetchone()
        return _json.loads(row[0])

    assert tags(tagged) == ["note", "story"] and tags(plain) == []
