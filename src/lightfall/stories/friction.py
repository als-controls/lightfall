"""The friction backlog: everything actors struggled with, grouped across runs.

Grouping is deterministic: by the control or panel a line names (quoted names, "X tab",
"X button", "X panel"), else by panel, else "other". An optional digest agent may merge
groups and add summaries; counts and links always come from the data."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from lightfall.stories.results import RunRecord

_QUOTED = re.compile(r"[\"“'‘`]([^\"”'’`]{2,48})[\"”'’`]")
_NAMED = re.compile(
    r"\b([A-Z][\w./-]*(?:\s+[A-Z][\w./-]*){0,3})\s+(tab|button|panel|dialog|field|list|tree)\b")
_PANEL = re.compile(r"\b(\w+(?:\s+\w+)?)\s+panel\b", re.I)
_QUOTED_NAMED = re.compile(
    r"[\"“'‘`]([^\"”'’`]{1,40})[\"”'’`]\s+(tab|button|panel|dialog|field|list|tree)\b", re.I)
_NOISE = {"the", "a", "an", "this", "that", "my", "it"}


@dataclass
class Line:
    text: str
    story: str
    title: str
    version: str
    run_dir: Path | None
    started: str


@dataclass
class Group:
    key: str
    lines: list[Line] = field(default_factory=list)
    summary: str = ""

    @property
    def count(self) -> int:
        return len(self.lines)

    @property
    def versions(self) -> list[str]:
        return [v for v, _ in Counter(ln.version for ln in self.lines).most_common()]

    @property
    def latest(self) -> str:
        return max((ln.started for ln in self.lines), default="")


def collect(records: list[RunRecord]) -> list[Line]:
    return [Line(text.strip(), r.story_id, r.title, r.version, r.dir, r.started)
            for r in records for text in r.friction if text.strip()]


def _norm(name: str) -> str:
    words = [w for w in re.split(r"\s+", name.strip().strip(".:,;").casefold())
             if w not in _NOISE]
    return " ".join(words)


#: Surface actions and tools: quoted, they say how the actor tried, not what it was about.
_ACTIONS = {"click", "double_click", "right_click", "check", "uncheck", "fill", "select",
            "press", "scroll_to", "open_panel", "close", "ui_act", "ui_snapshot", "ui_wait",
            "screenshot", "run_finished", "idle", "space", "enter", "end"}
_LABEL = re.compile(r"^\s*\*\*([^*]{2,48}?):?\*\*:?")


def key_of(text: str) -> str:
    """The control or panel a friction line is about: the actor's own bold label, a named
    control ("All tab"), a quoted name, a panel, else "other"."""
    label = _LABEL.match(text)
    if label and _norm(label.group(1)):
        return _norm(label.group(1))
    # A named control beats a panel ("the Devices panel opened on the Favorites tab" is
    # about the tab); a quoted name before a control word is a named control too.
    named = [(m.group(1), m.group(2)) for m in _QUOTED_NAMED.finditer(text)]
    named += [(m.group(1), m.group(2)) for m in _NAMED.finditer(text)]
    named = [(_norm(n), kind.lower()) for n, kind in named if _norm(n)]
    for name, kind in sorted(named, key=lambda nk: nk[1] == "panel"):
        return f"{name} {kind}"
    quoted = [_norm(q) for q in _QUOTED.findall(text)
              if len(q.split()) <= 5 and q.strip().casefold() not in _ACTIONS]
    quoted = [q for q in quoted if q]
    if quoted:
        return quoted[0]
    panel = _PANEL.search(text)
    if panel and _norm(panel.group(1)):
        return f"{_norm(panel.group(1))} panel"
    return "other"


def group(lines: list[Line]) -> list[Group]:
    groups: dict[str, Group] = {}
    for ln in lines:
        k = key_of(ln.text)
        groups.setdefault(k, Group(k)).lines.append(ln)
    return sorted(groups.values(), key=lambda g: (g.key == "other", -g.count, g.key))


def merge(groups: list[Group], merges: dict[str, list[str]],
          summaries: dict[str, str] | None = None) -> list[Group]:
    """Apply a digest's merges ({new key: [old keys]}); counts come from the lines."""
    by_key = {g.key: g for g in groups}
    taken: set[str] = set()
    out: list[Group] = []
    for new, olds in merges.items():
        lines = [ln for o in olds if o in by_key and o not in taken for ln in by_key[o].lines]
        taken.update(o for o in olds if o in by_key)
        if lines:
            out.append(Group(new, lines))
    out += [g for g in groups if g.key not in taken]
    for g in out:
        g.summary = (summaries or {}).get(g.key, g.summary)
    return sorted(out, key=lambda g: (g.key == "other", -g.count))


def backlog_markdown(groups: list[Group], *, examples: int = 3) -> str:
    total = sum(g.count for g in groups)
    lines = ["# Friction backlog", "",
             f"{total} friction notes from story runs, in {len(groups)} groups, most "
             "frequent first.", ""]
    for g in groups:
        lines += [f"## {g.key} ({g.count})", ""]
        if g.summary:
            lines += [g.summary, ""]
        lines.append(f"Seen in: {', '.join(g.versions)}; stories: "
                     + ", ".join(sorted({ln.title or ln.story for ln in g.lines})))
        lines.append("")
        for ln in sorted(g.lines, key=lambda x: x.started, reverse=True)[:examples]:
            link = f" ([run]({ln.run_dir.as_uri()}))" if ln.run_dir else ""
            lines.append(f"- {ln.text}{link}")
        lines.append("")
    return "\n".join(lines)


def write_backlog(groups: list[Group], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(backlog_markdown(groups), encoding="utf-8")
    return path
