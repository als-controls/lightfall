"""'Suggest expectations' for the Stories editor: one short ``story-author`` session.

``start_suggestion`` returns a started ``Conversation`` (GUI-thread safe: no pumping) and
a finalizer; ``parse_suggestions`` turns the agent's answer into expectation lines."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MAX_NAMES = 120


@dataclass
class Suggestion:
    expect: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    error: str | None = None


def parse_suggestions(text: str) -> list[str]:
    """The ``expect`` list from a JSON answer; else bullet lines; else nothing."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            items = data.get("expect") if isinstance(data, dict) else None
            if isinstance(items, list):
                return [str(i).strip() for i in items if str(i).strip()]
        except json.JSONDecodeError:
            pass
    lines = [ln.strip()[1:].strip() for ln in (text or "").splitlines()
             if ln.strip().startswith(("-", "*"))]
    return [ln for ln in lines if ln]


def prompt_for(title: str, given: str, story: str, devices: list[str],
               plans: list[str]) -> str:
    parts = [f"Title: {title.strip() or '(untitled)'}"]
    if given.strip():
        parts.append(f"Given: {given.strip()}")
    parts.append(f"Story: {story.strip()}")
    parts.append("Devices: " + (", ".join(sorted(devices)[:MAX_NAMES]) or "(none known)"))
    parts.append("Plans: " + (", ".join(sorted(plans)[:MAX_NAMES]) or "(none known)"))
    return "\n\n".join(parts)


def known_names() -> tuple[list[str], list[str]]:
    """Device and plan names in this session (empty lists when unavailable)."""
    devices: list[str] = []
    plans: list[str] = []
    try:
        from lightfall.devices import DeviceCatalog

        devices = list((DeviceCatalog.get_instance().get_all_ophyd_devices() or {}).keys())
    except Exception:  # noqa: BLE001
        pass
    try:
        from lightfall.acquire.plans.registry import get_registry

        plans = list(get_registry().plan_names)
    except Exception:  # noqa: BLE001
        pass
    return devices, plans


def start_suggestion(title: str, given: str, story: str, window: Any, *,
                     devices: list[str] | None = None, plans: list[str] | None = None,
                     make_agent: Callable | None = None):
    """Start a ``story-author`` conversation; returns (conversation, finalize)."""
    from lightfall.stories.agents import Conversation, stop_agent
    from lightfall.stories.agents import make_agent as default_make_agent

    if devices is None or plans is None:
        d, p = known_names()
        devices = d if devices is None else devices
        plans = p if plans is None else plans
    agent, _resolved = (make_agent or default_make_agent)("story-author", window)
    conv = Conversation(agent, prompt_for(title, given, story, devices, plans),
                        next_prompt=lambda turn, last: None,
                        answer_question=lambda q: "Answer from what you were given.",
                        deadline=time.monotonic() + 120)

    def finalize() -> Suggestion:
        stop_agent(agent)
        r = conv.result
        items = parse_suggestions(r.final_text)
        error = None
        if r.errors:
            error = "; ".join(r.errors)
        elif not items:
            error = "the assistant gave no usable suggestions"
        return Suggestion(items, r.cost_usd, error)

    conv.start()
    return conv, finalize
