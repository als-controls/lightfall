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
