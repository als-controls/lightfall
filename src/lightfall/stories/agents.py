"""Agent sessions of a story run: the actor, the (injected) assistant, the verifier."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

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


def drive(agent: Any, first_prompt: str, *, next_prompt: Callable[[int, str], str | None],
          answer_question: Callable[[str], str], deadline: float,
          pump: Callable[[Callable[[], bool], float], bool]) -> DriveResult:
    """Run a conversation: prompt, wait, then let *next_prompt* answer until it says None."""
    result = DriveResult()
    done = {"flag": False}

    def on_result(info: dict) -> None:
        if info.get("text"):
            result.texts.append(str(info["text"]))
        result.turns += int(info.get("num_turns") or 1)
        result.cost_usd += float(info.get("total_cost_usd") or 0.0)
        result.input_tokens += int(info.get("input_tokens") or 0)
        result.output_tokens += int(info.get("output_tokens") or 0)

    def on_tool(_name: str, _input: dict) -> None:
        result.tool_calls += 1

    def on_tool_result(_id: str, payload: dict) -> None:
        if isinstance(payload, dict) and payload.get("is_error"):
            result.tool_errors += 1

    def on_question(request_id: str, questions: list) -> None:
        result.questions += 1
        answers = {q.get("question", str(i)): choose(q, answer_question)
                   for i, q in enumerate(questions or [])}
        agent.respond_to_question(request_id, answers)

    agent.message_received.connect(result.texts.append)
    agent.result_received.connect(on_result)
    agent.tool_called.connect(on_tool)
    agent.tool_result.connect(on_tool_result)
    agent.error_occurred.connect(result.errors.append)
    agent.query_completed.connect(lambda: done.update(flag=True))
    try:
        agent.question_requested.connect(on_question)
    except Exception:  # noqa: BLE001 - older signal shapes
        pass

    t0 = time.monotonic()
    prompt: str | None = first_prompt
    turn = 0
    while prompt is not None:
        done["flag"] = False
        agent.query_sync(prompt)
        result.finished = pump(lambda: done["flag"], max(1.0, deadline - time.monotonic()))
        if not result.finished:
            result.errors.append("timed out")
            break
        prompt = next_prompt(turn, result.texts[-1] if result.texts else "")
        if prompt is not None:
            result.operator_turns += 1
        turn += 1
    result.wall_s = round(time.monotonic() - t0, 1)
    result.final_text = result.texts[-1] if result.texts else ""
    return result


def make_agent(spec_name: str, target_window: Any, *, model: str | None = None,
               max_turns: int | None = None, extra_tool_servers=()):
    """A headless session of the agent spec *spec_name* (bypass mode: nobody to approve).

    Returns (agent, resolved settings as a dict with their sources)."""
    from lightfall.agents.registry import AgentSpecRegistry
    from lightfall.agents.session_settings import resolve
    from lightfall.claude.agent import QtClaudeAgent

    spec = AgentSpecRegistry.get_instance().get(spec_name)
    if spec is None:
        raise ValueError(f"no agent spec named '{spec_name}'")
    r = resolve(spec, model=model, max_turns=max_turns)
    agent = QtClaudeAgent(target_window, permission_mode="bypassPermissions",
                          require_approval=False, model=r.model, effort=r.effort,
                          max_turns=r.max_turns, backend=r.backend, spec=spec,
                          extra_tool_servers=extra_tool_servers)
    resolved = {"agent": spec_name, "scope": spec.scope, "backend": r.backend,
                "model": r.model, "effort": r.effort, "max_turns": r.max_turns,
                "source": r.source}
    return agent, resolved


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


def run_actor(story, sim, trace, *, actor: str | None = None, model: str | None = None) -> ActorResult:
    from lightfall.stories.trace import attach_agent

    agent, resolved = make_agent(actor or story.agents.actor, sim.window, model=model)
    attach_agent(trace, agent, "actor")
    try:
        result = drive(agent, actor_prompt(story),
                       next_prompt=lambda turn, last: None,
                       answer_question=lambda q: "Use your best judgement and carry on.",
                       deadline=time.monotonic() + story.timeout_s, pump=sim.pump)
    finally:
        stop_agent(agent)
    result.resolved = resolved
    steps, friction, na = parse_actor(result.final_text)
    return ActorResult(result, steps, friction, na)


def run_injected(story, sim, trace, *, assistant: str | None = None,
                 model: str | None = None) -> DriveResult:
    """Prompt the assistant directly with the story (no actor, no window driving)."""
    from lightfall.stories.trace import attach_agent

    agent, resolved = make_agent(assistant or story.agents.assistant, sim.window, model=model,
                                 max_turns=story.max_turns)
    attach_agent(trace, agent, "assistant")
    replies = list(story.operator_replies)

    def next_prompt(turn: int, last: str) -> str | None:
        if turn >= len(replies):
            return None
        trace.add("operator", text=replies[turn])
        return replies[turn]

    def answer(question: str) -> str:
        trace.add("question", text=question)
        return replies[0] if replies else "I'm not available; use your best judgement."

    try:
        result = drive(agent, story.story.strip(), next_prompt=next_prompt,
                       answer_question=answer,
                       deadline=time.monotonic() + story.timeout_s, pump=sim.pump)
    finally:
        stop_agent(agent)
    result.resolved = resolved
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


def run_verifier(story, sim, trace, *, verifier: str | None = None,
                 model: str | None = None) -> tuple[list[Verdict], DriveResult]:
    if not story.expect:
        return [], DriveResult(finished=True)
    from lightfall.stories.evidence import EVIDENCE_TOOLS, evidence_server

    server = evidence_server(trace, sim)
    agent, resolved = make_agent(verifier or story.agents.verifier, sim.window, model=model,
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

    try:
        result = drive(agent, verifier_prompt(story, overview), next_prompt=next_prompt,
                       answer_question=lambda q: "No one can answer; decide from evidence.",
                       deadline=time.monotonic() + 900, pump=sim.pump)
    finally:
        stop_agent(agent)
    result.resolved = resolved
    verdicts = parse_verdicts(result.final_text, story.expect)
    if verdicts is None:
        verdicts = [Verdict(e, "unclear", [], "the verifier's answer could not be parsed")
                    for e in story.expect]
    return verdicts, result
