"""``stories friction --digest``: one friction-digest session over the grouped backlog.
Headless (it boots no window); the merge is checked so counts stay true."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

from lightfall.stories.friction import Group, merge
from lightfall.utils.logging import logger


def digest_prompt(groups: list[Group], examples: int = 3) -> str:
    payload = [{"key": g.key, "count": g.count,
                "examples": [ln.text[:300] for ln in g.lines[:examples]]} for g in groups]
    return "Friction groups:\n" + json.dumps(payload, indent=1)


def parse_digest(text: str, keys: set[str]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Merges and summaries from the agent's answer; keys it did not mention stay alone,
    keys it invented are dropped."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}, {}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}, {}
    merges: dict[str, list[str]] = {}
    summaries: dict[str, str] = {}
    used: set[str] = set()
    for g in data.get("groups") or []:
        sources = [k for k in g.get("from") or [] if k in keys and k not in used]
        if not sources:
            continue
        new = str(g.get("key") or sources[0]).strip().lower() or sources[0]
        merges.setdefault(new, []).extend(sources)
        used.update(sources)
        if g.get("summary"):
            summaries[new] = str(g["summary"]).strip()
    return merges, summaries


def digest_groups(groups: list[Group], *, run: Callable[[str], str] | None = None) -> list[Group]:
    """Merge and summarize *groups* with the digest agent (``run(prompt) -> text`` for
    tests); on any failure the groups come back unchanged."""
    if len(groups) < 2:
        return groups
    try:
        text = (run or _run_agent)(digest_prompt(groups))
    except Exception as e:  # noqa: BLE001 - the backlog without a digest is still right
        logger.warning("friction digest failed; keeping the plain grouping: {}", e)
        return groups
    merges, summaries = parse_digest(text, {g.key for g in groups})
    return merge(groups, merges, summaries) if merges else groups


def _run_agent(prompt: str) -> str:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    from lightfall.stories.agents import Conversation, make_agent, stop_agent

    app = QApplication.instance() or QApplication([])
    from lightfall.agents import builtin_agents_dir
    from lightfall.agents.registry import AgentSpecRegistry

    AgentSpecRegistry.get_instance().register_scope_dir("core", builtin_agents_dir())
    agent, _ = make_agent("friction-digest", None)
    conv = Conversation(agent, prompt, next_prompt=lambda t, last: None,
                        answer_question=lambda q: "", deadline=time.monotonic() + 180)
    conv.start()
    while not conv.done:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    stop_agent(agent)
    _ = app
    if conv.result.errors:
        raise RuntimeError("; ".join(conv.result.errors))
    return conv.result.final_text

