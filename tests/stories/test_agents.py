"""Story agent drivers with a fake agent (no tokens), evidence helpers."""

import time

from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.stories.agents import drive, parse_actor, parse_verdicts
from lightfall.stories.evidence import runs_from_documents


class FakeAgent(QObject):
    message_received = Signal(str)
    result_received = Signal(dict)
    tool_called = Signal(str, dict)
    tool_result = Signal(str, dict)
    error_occurred = Signal(str)
    query_completed = Signal()
    question_requested = Signal(str, list)

    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)
        self.prompts = []
        self.answers = []

    def query_sync(self, prompt):
        self.prompts.append(prompt)
        text = self.replies.pop(0)

        def finish():
            if text.startswith("ASK:"):
                self.question_requested.emit("q1", [{"question": text[4:]}])
            self.tool_called.emit("mcp__qt__ui_snapshot", {})
            self.result_received.emit({"text": text, "num_turns": 2, "total_cost_usd": 0.01})
            self.query_completed.emit()

        QTimer.singleShot(10, finish)

    def respond_to_question(self, request_id, answers):
        self.answers.append(answers)


def _pump(qtbot):
    def pump(cond, timeout):
        try:
            qtbot.waitUntil(lambda: bool(cond()), timeout=int(timeout * 1000))
            return True
        except Exception:  # noqa: BLE001
            return bool(cond())
    return pump


def test_drive_runs_operator_turns_and_answers_questions(qtbot):
    agent = FakeAgent(["ASK:Is the sample centred?", "done"])
    replies = ["Confirmed."]
    result = drive(agent, "align", next_prompt=lambda t, last: replies[t] if t < 1 else None,
                   answer_question=lambda q: "Yes, centred.", deadline=time.monotonic() + 10,
                   pump=_pump(qtbot))
    assert agent.prompts == ["align", "Confirmed."]
    assert agent.answers == [{"Is the sample centred?": "Yes, centred."}]
    assert result.finished and result.final_text == "done"
    assert (result.turns, result.questions, result.operator_turns, result.tool_calls) == (4, 1, 1, 2)
    assert round(result.cost_usd, 2) == 0.02


ACTOR_TEXT = """I did it.

STEPS:
- opened the Devices panel
- set sample_lift to 1200

FRICTION:
- the All tab was not selected; clicked it
"""


def test_parse_actor_sections():
    steps, friction, na = parse_actor(ACTOR_TEXT)
    assert steps == ["opened the Devices panel", "set sample_lift to 1200"]
    assert friction == ["the All tab was not selected; clicked it"]
    assert na is None
    assert parse_actor("NOT APPLICABLE: no stage connected")[2] == "no stage connected"


def test_parse_verdicts_fills_missing_and_rejects_garbage():
    text = ('{"verdicts": [{"expect": "A", "verdict": "PASS", "evidence": ["run u1"], '
            '"reasoning": "ok"}]}')
    v = parse_verdicts(text, ["A", "B"])
    assert [(x.expect, x.verdict) for x in v] == [("A", "pass"), ("B", "unclear")]
    assert parse_verdicts("no json here", ["A"]) is None


def test_runs_from_documents():
    docs = [("start", {"uid": "u1", "plan_name": "scan", "plan_args": {"num": 3}}),
            ("descriptor", {"uid": "d1", "run_start": "u1"}),
            ("event", {"descriptor": "d1"}), ("event", {"descriptor": "d1"}),
            ("stop", {"run_start": "u1", "exit_status": "success"})]
    (run,) = runs_from_documents(docs)
    assert (run["plan"], run["events"], run["exit_status"]) == ("scan", 2, "success")


def test_choose_picks_an_option_label_for_multiple_choice():
    from lightfall.stories.agents import choose

    q = {"question": "Load skill?", "options": [{"label": "Allow once"},
                                               {"label": "Always allow"}, {"label": "Deny"}]}
    assert choose(q, lambda _t: "Use your best judgement.") == "Allow once"
    assert choose(q, lambda _t: "Deny it, please") == "Deny"
    assert choose({"question": "Which seed?"}, lambda _t: "seed a") == "seed a"


class SlowAgent(FakeAgent):
    """Never completes a turn unless cancelled."""

    def __init__(self):
        super().__init__([])
        self.cancelled = False

    def query_sync(self, prompt):
        self.prompts.append(prompt)

    def cancel(self):
        self.cancelled = True
        return True


def test_conversation_finishes_by_signal_without_pumping(qtbot):
    from lightfall.stories.agents import Conversation

    agent = FakeAgent(["one", "two"])
    conv = Conversation(agent, "go", next_prompt=lambda t, last: "more" if t == 0 else None,
                        answer_question=lambda q: "", deadline=time.monotonic() + 10)
    with qtbot.waitSignal(conv.finished, timeout=3000) as sig:
        conv.start()
    result = sig.args[0]
    assert agent.prompts == ["go", "more"] and result.finished and result.final_text == "two"


def test_conversation_cancel_stops_the_agent(qtbot):
    from lightfall.stories.agents import Conversation

    agent = SlowAgent()
    conv = Conversation(agent, "go", next_prompt=lambda t, last: None,
                        answer_question=lambda q: "", deadline=time.monotonic() + 10)
    conv.start()
    with qtbot.waitSignal(conv.finished, timeout=1000):
        conv.cancel()
    assert agent.cancelled and conv.result.errors == ["aborted"] and not conv.result.finished


def test_conversation_times_out(qtbot):
    from lightfall.stories.agents import Conversation

    conv = Conversation(SlowAgent(), "go", next_prompt=lambda t, last: None,
                        answer_question=lambda q: "", deadline=time.monotonic() + 0.2)
    with qtbot.waitSignal(conv.finished, timeout=3000):
        conv.start()
    assert conv.result.errors == ["timed out"]


# --- approvals: operator -------------------------------------------------------------

def test_operator_approver_allows_and_records_prompts_and_proposals():
    from types import SimpleNamespace

    from lightfall.agents.work_grant import Envelope, Grant
    from lightfall.stories.agents import attach_approver
    from lightfall.stories.checks import evaluate
    from lightfall.stories.model import Story
    from lightfall.stories.trace import Trace

    class Agent(QObject):
        permission_requested = Signal(str, str, dict)
        work_approval_requested = Signal(str, dict)
        grant_changed = Signal(object)

        def __init__(self):
            super().__init__()
            self.answers = []
            self.permission_manager = SimpleNamespace(
                grant_note=lambda rid: "sample_x target 12, approved up to 8" if rid == "p2" else "")

        def respond_to_permission(self, request_id, allowed, **kw):
            self.answers.append((request_id, allowed))

        def respond_to_work_approval(self, request_id, approved, reason=""):
            self.answers.append((request_id, approved, reason))

    agent, trace = Agent(), Trace()
    attach_approver(trace, agent)
    envelope = {"motors": [{"name": "sample_x", "min": 3.0, "max": 8.0, "max_moves": 5}],
                "max_minutes": 10}
    agent.work_approval_requested.emit("w1", {"title": "Align", "steps": ["a"],
                                              "envelope": envelope, "motors": [], "warnings": []})
    agent.permission_requested.emit("p1", "mcp__plan_tools__lightfall_run_plan_code", {"code": "x"})
    agent.permission_requested.emit("p2", "mcp__device_tools__lightfall_move_motor",
                                    {"name": "sample_x", "position": 12})
    grant = Grant(Envelope.from_dict(envelope))
    agent.grant_changed.emit(grant)  # in force: not an event
    grant.end("the turn finished")
    agent.grant_changed.emit(grant)

    assert agent.answers == [("w1", True, ""), ("p1", True), ("p2", True)]
    kinds = [(e["kind"], e.get("name")) for e in trace.events]
    assert kinds == [("proposal", "Align"), ("approval", "lightfall_run_plan_code"),
                     ("approval", "lightfall_move_motor"), ("grant_ended", "the turn finished")]
    import json

    assert json.loads(trace.events[0]["envelope"]) == envelope  # the trace keeps JSON text
    assert trace.events[2]["outside"] == "sample_x target 12, approved up to 8"
    assert trace.events[3]["used"].startswith("0 of 5 moves")

    story = Story.model_validate({
        "title": "t", "story": "s", "approvals": "operator", "checks": [
            {"count": {"proposal": {"min": 1, "max": 1}}},
            {"count": {"approval:lightfall_move_motor": {"max": 0}}}]})
    assert story.approvals == "operator"
    results = [evaluate(check, trace.events, {}) for check in story.checks]
    assert [r.passed for r in results] == [True, False]


def test_make_agent_turns_prompts_on_only_when_asked(monkeypatch):
    from types import SimpleNamespace

    from lightfall.agents import registry, session_settings
    from lightfall.claude import agent as agent_mod
    from lightfall.stories import agents as story_agents

    made = []
    monkeypatch.setattr(registry.AgentSpecRegistry, "get_instance", classmethod(
        lambda cls: SimpleNamespace(get=lambda name: SimpleNamespace(name=name, scope="x"))))
    monkeypatch.setattr(session_settings, "resolve", lambda spec, **kw: SimpleNamespace(
        model="m", effort="", max_turns=5, backend="claude-code", source={}))
    monkeypatch.setattr(agent_mod, "QtClaudeAgent",
                        lambda window, **kw: made.append(kw) or object())
    story_agents.make_agent("lightfall", None)
    story_agents.make_agent("lightfall", None, approvals=True)
    assert [(k["permission_mode"], k["require_approval"]) for k in made] == [
        ("bypassPermissions", False), ("default", True)]
