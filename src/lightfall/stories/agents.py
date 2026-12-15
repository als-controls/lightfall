"""Agent sessions of a story run: the actor, the (injected) assistant, the verifier.

Each role has a ``prepare_*`` function that builds the agent session and its
``Conversation`` (not started) plus a finalizer that turns it into a result. The live app
starts the conversation and reacts to ``finished``; headless runs use ``run_*``, which
start it and pump the event loop until it finishes."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.utils.logging import logger


@dataclass
class DriveResult:
    finished: bool = False
    final_text: str = ""
    texts: list[str] = field(default_factory=list)
    turns: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    questions: int = 0
    operator_turns: int = 0
    errors: list[str] = field(default_factory=list)
    wall_s: float = 0.0
    resolved: dict[str, Any] = field(default_factory=dict)

    def metrics(self) -> dict:
        return {k: getattr(self, k) for k in ("turns", "cost_usd", "input_tokens",
                                               "output_tokens", "tool_calls", "tool_errors",
                                               "questions", "operator_turns", "wall_s")}


def choose(question: dict, answer_question: Callable[[str], str]) -> str:
    """The answer to one question. A multiple-choice question (a skill-load or other
    approval prompt) needs one of its option labels, or it counts as declined: the
    operator takes the first option, which is the one that lets the work go on."""
    text = answer_question(question.get("question", ""))
    labels = [o.get("label") for o in question.get("options") or [] if o.get("label")]
    if not labels:
        return text
    for label in labels:
        if label.casefold() in text.casefold():
            return label
    return labels[0]


class Conversation(QObject):
    """One agent conversation driven by the agent's signals, with no event-loop pumping:
    send the prompt; on each ``query_completed`` ask *next_prompt* for the next one, until
    it says None. Emits ``finished(DriveResult)`` exactly once: done, timed out at
    *deadline* (a ``time.monotonic()`` value), or cancelled."""

    finished = Signal(object)
    turn_done = Signal(int)

    def __init__(self, agent: Any, first_prompt: str, *,
                 next_prompt: Callable[[int, str], str | None],
                 answer_question: Callable[[str], str], deadline: float) -> None:
        super().__init__()
        self.agent = agent
        self.result = DriveResult()
        self.deadline = deadline
        self._first = first_prompt
        self._next = next_prompt
        self._answer = answer_question
        self._turn = 0
        self._done = False
        self._interject: str | None = None
        self._t0 = 0.0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self.cancel("timed out"))

        agent.message_received.connect(self._on_text)
        agent.result_received.connect(self._on_result)
        agent.tool_called.connect(self._on_tool)
        agent.tool_result.connect(self._on_tool_result)
        agent.error_occurred.connect(self._on_error)
        agent.query_completed.connect(self._on_completed)
        try:
            agent.question_requested.connect(self._on_question)
        except Exception:  # noqa: BLE001 - older signal shapes
            pass

    @property
    def done(self) -> bool:
        return self._done

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._timer.start(max(1, int((self.deadline - self._t0) * 1000)))
        self.agent.query_sync(self._first)

    def cancel(self, reason: str = "aborted") -> None:
        """Stop the agent's current turn and finish with *reason* as an error."""
        if self._done:
            return
        try:
            self.agent.cancel()
        except Exception:  # noqa: BLE001
            logger.debug("stories: agent cancel failed", exc_info=True)
        self._finish(error=reason)

    # --- agent signals -----------------------------------------------------------------
    def _on_text(self, text: str) -> None:
        if not self._done and text:
            self.result.texts.append(text)

    def _on_error(self, text: str) -> None:
        if not self._done:
            self.result.errors.append(text)

    def _on_result(self, info: dict) -> None:
        if self._done:
            return
        r = self.result
        if info.get("text"):
            r.texts.append(str(info["text"]))
        r.turns += int(info.get("num_turns") or 1)
        r.cost_usd += float(info.get("total_cost_usd") or 0.0)
        r.input_tokens += int(info.get("input_tokens") or 0)
        r.output_tokens += int(info.get("output_tokens") or 0)

    def _on_tool(self, _name: str, _input: dict) -> None:
        if not self._done:
            self.result.tool_calls += 1

    def _on_tool_result(self, _id: str, payload: dict) -> None:
        if not self._done and isinstance(payload, dict) and payload.get("is_error"):
            self.result.tool_errors += 1

    def _on_question(self, request_id: str, questions: list) -> None:
        if self._done:
            return
        self.result.questions += 1
        answers = {q.get("question", str(i)): choose(q, self._answer)
                   for i, q in enumerate(questions or [])}
        self.agent.respond_to_question(request_id, answers)

    def interject(self, text: str) -> None:
        """Say *text* now: stop the agent's turn and send it as the next prompt (an
        operator who interrupts). If no turn is running it is simply the next prompt."""
        if self._done:
            return
        self._interject = text
        busy = getattr(self.agent, "is_busy", None)
        if callable(busy) and not busy():
            self._send_interject()
            return
        try:
            self.agent.cancel()
        except Exception:  # noqa: BLE001
            logger.debug("stories: cancel for an interjection failed", exc_info=True)
        # If the cancelled turn never reports completion, say it anyway.
        QTimer.singleShot(10_000, lambda: self._interject and self._send_interject())

    def _send_interject(self) -> None:
        text, self._interject = self._interject, None
        if text and not self._done:
            self.result.operator_turns += 1
            self.agent.query_sync(text)

    def _on_completed(self) -> None:
        if self._done:
            return
        if self._interject is not None:
            self._send_interject()
            return
        r = self.result
        prompt = self._next(self._turn, r.texts[-1] if r.texts else "")
        self.turn_done.emit(self._turn)
        self._turn += 1
        if prompt is None:
            r.finished = True
            self._finish()
            return
        r.operator_turns += 1
        self.agent.query_sync(prompt)

    def _finish(self, error: str | None = None) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        r = self.result
        if error:
            r.errors.append(error)
        r.wall_s = round(time.monotonic() - self._t0, 1) if self._t0 else 0.0
        r.final_text = r.texts[-1] if r.texts else ""
        self.finished.emit(r)


def wait(conv: Conversation, pump: Callable[[Callable[[], bool], float], bool]) -> DriveResult:
    """Start *conv* and pump the event loop until it finishes (headless runs only)."""
    conv.start()
    if not pump(lambda: conv.done, max(1.0, conv.deadline - time.monotonic()) + 5.0):
        conv.cancel("timed out")
    return conv.result


def drive(agent: Any, first_prompt: str, *, next_prompt: Callable[[int, str], str | None],
          answer_question: Callable[[str], str], deadline: float,
          pump: Callable[[Callable[[], bool], float], bool]) -> DriveResult:
    """Run a conversation and wait for it (headless). See ``Conversation``."""
    return wait(Conversation(agent, first_prompt, next_prompt=next_prompt,
                             answer_question=answer_question, deadline=deadline), pump)


def make_agent(spec_name: str, target_window: Any, *, model: str | None = None,
               max_turns: int | None = None, extra_tool_servers=(), approvals: bool = False):
    """A headless session of the agent spec *spec_name*. Bypass mode (nobody to
    approve) unless *approvals*, in which case the caller must answer the prompts
    (see ``attach_approver``).

    Returns (agent, resolved settings as a dict with their sources)."""
    from lightfall.agents.registry import AgentSpecRegistry
    from lightfall.agents.session_settings import resolve
    from lightfall.claude.agent import QtClaudeAgent

    spec = AgentSpecRegistry.get_instance().get(spec_name)
    if spec is None:
        raise ValueError(f"no agent spec named '{spec_name}'")
    r = resolve(spec, model=model, max_turns=max_turns)
    agent = QtClaudeAgent(target_window,
                          permission_mode="default" if approvals else "bypassPermissions",
                          require_approval=approvals, model=r.model, effort=r.effort,
                          max_turns=r.max_turns, backend=r.backend, spec=spec,
                          extra_tool_servers=extra_tool_servers)
    resolved = {"agent": spec_name, "scope": spec.scope, "backend": r.backend,
                "model": r.model, "effort": r.effort, "max_turns": r.max_turns,
                "source": r.source}
    return agent, resolved


def attach_approver(trace, agent: Any) -> None:
    """An operator who allows every prompt, recording each in the trace.

    ``approval`` events are per-call prompts (``outside`` says why a call fell outside
    approved work, if any was in force); ``proposal`` events are multi-step work
    proposals with their envelope; ``grant_ended`` says how an approval ended."""

    def on_permission(request_id: str, tool_name: str, tool_input: dict) -> None:
        manager = getattr(agent, "permission_manager", None)
        outside = manager.grant_note(request_id) if hasattr(manager, "grant_note") else ""
        trace.add("approval", name=tool_name.split("__")[-1], input=tool_input,
                  outside=outside)
        agent.respond_to_permission(request_id, allowed=True)

    def on_proposal(request_id: str, view: dict) -> None:
        trace.add("proposal", name=str(view.get("title", "")), steps=view.get("steps"),
                  envelope=view.get("envelope"), motors=view.get("motors"),
                  warnings=view.get("warnings"))
        agent.respond_to_work_approval(request_id, True, "")

    def on_grant(grant: Any) -> None:
        if grant is not None and grant.ended is not None:
            trace.add("grant_ended", name=str(grant.ended), used=grant.usage_text())

    agent.permission_requested.connect(on_permission)
    agent.work_approval_requested.connect(on_proposal)
    agent.grant_changed.connect(on_grant)


def stop_agent(agent: Any) -> None:
    try:
        agent.stop(wait_ms=10000)
    except Exception:  # noqa: BLE001
        logger.debug("stories: agent stop failed", exc_info=True)


# --- actor -------------------------------------------------------------------------------

@dataclass
class ActorResult:
    drive: DriveResult
    steps: list[str]
    friction: list[str]
    not_applicable: str | None


def _section(text: str, name: str) -> list[str]:
    m = re.search(rf"^{name}:\s*$(.*?)(?=^[A-Z][A-Z ]+:\s*$|\Z)", text, re.M | re.S)
    if not m:
        return []
    items = [ln.strip().lstrip("-*").strip() for ln in m.group(1).splitlines()]
    return [i for i in items if i and i.lower() != "none"]


def actor_prompt(story) -> str:
    parts = []
    if story.given.strip():
        parts.append(f"Given (check this first):\n{story.given.strip()}")
    parts.append(f"Your task:\n{story.story.strip()}")
    if story.operator.strip():
        parts.append(f"How you behave and answer when the assistant asks you something:\n"
                     f"{story.operator.strip()}")
    return "\n\n".join(parts)


def parse_actor(text: str) -> tuple[list[str], list[str], str | None]:
    na = re.search(r"NOT APPLICABLE:\s*(.+)", text)
    return _section(text, "STEPS"), _section(text, "FRICTION"), (na.group(1).strip() if na else None)


def prepare_actor(story, host, trace, *, actor: str | None = None, model: str | None = None
                  ) -> tuple[Conversation, Callable[[], ActorResult]]:
    """The actor's conversation (not started) and a finalizer that yields its result."""
    from lightfall.stories.trace import attach_agent

    agent, resolved = make_agent(actor or story.agents.actor, host.window, model=model)
    attach_agent(trace, agent, "actor")
    conv = Conversation(agent, actor_prompt(story), next_prompt=lambda turn, last: None,
                        answer_question=lambda q: "Use your best judgement and carry on.",
                        deadline=time.monotonic() + story.timeout_s)

    def finalize() -> ActorResult:
        stop_agent(agent)
        conv.result.resolved = resolved
        steps, friction, na = parse_actor(conv.result.final_text)
        return ActorResult(conv.result, steps, friction, na)

    return conv, finalize


def run_actor(story, host, trace, *, actor: str | None = None,
              model: str | None = None) -> ActorResult:
    conv, finalize = prepare_actor(story, host, trace, actor=actor, model=model)
    try:
        wait(conv, host.pump)
    finally:
        result = finalize()
    return result


def prepare_injected(story, host, trace, *, assistant: str | None = None,
                     model: str | None = None) -> tuple[Conversation, Callable[[], DriveResult]]:
    """The assistant prompted directly with the story (no actor, no window driving)."""
    from lightfall.stories.trace import attach_agent

    approvals = getattr(story, "approvals", "none") == "operator"
    agent, resolved = make_agent(assistant or story.agents.assistant, host.window, model=model,
                                 max_turns=story.max_turns, approvals=approvals)
    attach_agent(trace, agent, "assistant")
    if approvals:
        attach_approver(trace, agent)
    replies = list(story.operator_replies)

    def next_prompt(turn: int, last: str) -> str | None:
        if turn >= len(replies):
            return None
        trace.add("operator", text=replies[turn])
        return replies[turn]

    def answer(question: str) -> str:
        trace.add("question", text=question)
        return replies[0] if replies else "I'm not available; use your best judgement."

    conv = Conversation(agent, story.story.strip(), next_prompt=next_prompt,
                        answer_question=answer, deadline=time.monotonic() + story.timeout_s)
    if story.operator_interrupts:
        watch_interrupts(conv, trace, story.operator_interrupts)

    def finalize() -> DriveResult:
        stop_agent(agent)
        conv.result.resolved = resolved
        return conv.result

    return conv, finalize


def watch_interrupts(conv: Conversation, trace, interrupts) -> None:
    """Fire each operator interrupt once, *wait_s* after its first matching event."""
    from lightfall.stories.checks import _matches, _parse_token
    from lightfall.utils.threads import invoke_in_main_thread

    pending = list(interrupts)

    def say(item) -> None:
        trace.add("operator", text=item.text, mid_turn=False, interrupted=True)
        conv.interject(item.text)

    def on_event(event: dict) -> None:
        if event.get("kind") == "operator":
            return
        for item in list(pending):
            kind, glob = _parse_token(item.after)
            if _matches(event, kind, glob):
                pending.remove(item)
                invoke_in_main_thread(
                    lambda item=item: QTimer.singleShot(int(item.wait_s * 1000),
                                                        lambda: say(item)))

    trace.add_listener(on_event)


def run_injected(story, host, trace, *, assistant: str | None = None,
                 model: str | None = None) -> DriveResult:
    conv, finalize = prepare_injected(story, host, trace, assistant=assistant, model=model)
    try:
        wait(conv, host.pump)
    finally:
        result = finalize()
    return result


# --- verifier ----------------------------------------------------------------------------

@dataclass
class Verdict:
    expect: str
    verdict: str  # pass | fail | unclear
    evidence: list[str]
    reasoning: str


def verifier_prompt(story, run_overview: dict) -> str:
    expects = "\n".join(f"- {e}" for e in story.expect)
    return (f"Story: {story.title}\n\nExpectations to judge:\n{expects}\n\n"
            f"Run overview (counts only; gather the evidence yourself): "
            f"{json.dumps(run_overview, default=str)}")


def parse_verdicts(text: str, expects: list[str]) -> list[Verdict] | None:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    out = []
    for item in data.get("verdicts", []):
        v = str(item.get("verdict", "unclear")).lower()
        out.append(Verdict(str(item.get("expect", "")),
                           v if v in ("pass", "fail", "unclear") else "unclear",
                           [str(e) for e in item.get("evidence", [])],
                           str(item.get("reasoning", ""))))
    judged = {v.expect for v in out}
    out += [Verdict(e, "unclear", [], "the verifier gave no verdict") for e in expects
            if e not in judged]
    return out


def prepare_verifier(story, host, trace, *, verifier: str | None = None,
                     model: str | None = None):
    """The verifier's conversation (None when the story has no expectations) and a
    finalizer returning ``(verdicts, DriveResult | None)``."""
    if not story.expect:
        return None, lambda: ([], None)
    from lightfall.stories.evidence import EVIDENCE_TOOLS, evidence_server

    server = evidence_server(trace, host)
    agent, resolved = make_agent(verifier or story.agents.verifier, host.window, model=model,
                                 extra_tool_servers=[("story", server, list(EVIDENCE_TOOLS))])
    overview = {"events": len(trace.events),
                "runs_started": len(trace.query(kind="run_start", limit=10_000)),
                "device_changes": len(trace.query(kind="device_change", limit=10_000))}
    asked = {"retry": False}

    def next_prompt(turn: int, last: str) -> str | None:
        if parse_verdicts(last, story.expect) is None and not asked["retry"]:
            asked["retry"] = True
            return "Answer with the single JSON object described in your instructions, nothing else."
        return None

    conv = Conversation(agent, verifier_prompt(story, overview), next_prompt=next_prompt,
                        answer_question=lambda q: "No one can answer; decide from evidence.",
                        deadline=time.monotonic() + 900)

    def finalize() -> tuple[list[Verdict], DriveResult]:
        stop_agent(agent)
        conv.result.resolved = resolved
        verdicts = parse_verdicts(conv.result.final_text, story.expect)
        if verdicts is None:
            verdicts = [Verdict(e, "unclear", [], "the verifier's answer could not be parsed")
                        for e in story.expect]
        return verdicts, conv.result

    return conv, finalize


def run_verifier(story, host, trace, *, verifier: str | None = None,
                 model: str | None = None) -> tuple[list[Verdict], DriveResult | None]:
    conv, finalize = prepare_verifier(story, host, trace, verifier=verifier, model=model)
    if conv is None:
        return finalize()
    try:
        wait(conv, host.pump)
    finally:
        out = finalize()
    return out
