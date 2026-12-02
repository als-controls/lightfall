"""The Markdown report (``report.md``) and combined ``result.json`` of a story run."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

VISIBILITY_NOTE = ("Only devices in Lightfall's catalog are watched; UI bound straight to a "
                   "PV, or a separately created device, is not visible here.")


def _check_mark(c: dict) -> str:
    if not c.get("applicable", True):
        return "N/A"
    return "PASS" if c["passed"] else "FAIL"


def _agent_line(role: str, block: dict | None) -> str:
    if not block:
        return ""
    a = block.get("agent") or {}
    m = block.get("metrics") or {}
    src = a.get("source") or {}
    return (f"| {role} | {a.get('agent', '')} ({a.get('scope', '')}) | {a.get('backend', '')} | "
            f"{a.get('model') or 'default'} ({src.get('model', '?')}) | "
            f"{a.get('effort') or 'default'} | {m.get('turns', 0)} | "
            f"${m.get('cost_usd', 0):.3f} |")


def _run_section(i: int, r: dict, touches: dict) -> list[str]:
    lines = [f"## Run {i} — {r.get('outcome', '?').upper()}"
             + (f" (seed `{r['seed']}`)" if r.get("seed") else ""), ""]
    if r.get("aborted"):
        lines += [f"**Aborted:** {r['aborted']}", ""]
    if r.get("error"):
        lines += [f"**Error:** {r['error']}", ""]
    if r.get("not_applicable"):
        lines += [f"**Not applicable:** {r['not_applicable']}", ""]
    rows = [x for x in (_agent_line("actor", r.get("actor")),
                        _agent_line("assistant", r.get("assistant")),
                        _agent_line("verifier", r.get("verifier"))) if x]
    if rows:
        lines += ["| role | agent | backend | model (from) | effort | turns | cost |",
                  "|---|---|---|---|---|---|---|", *rows, ""]
    if r.get("verdicts"):
        lines += ["### Expectations", "", "| expectation | verdict | evidence |", "|---|---|---|"]
        for v in r["verdicts"]:
            ev = "; ".join(v.get("evidence") or []) or "—"
            lines.append(f"| {v['expect']} | **{v['verdict']}** — {v.get('reasoning', '')} | {ev} |")
        lines.append("")
    if r.get("checks"):
        lines += ["### Checks", ""]
        lines += [f"- {_check_mark(c)} `{c['check']}` — {c['detail']}" for c in r["checks"]]
        lines.append("")
    actor = r.get("actor") or {}
    if actor.get("steps"):
        lines += ["### What happened", "", *[f"1. {s}" for s in actor["steps"]], ""]
    elif r.get("assistant"):
        text = (r["assistant"].get("text") or "").strip()
        lines += ["### What the assistant said last", "", "> " + text[:1500].replace("\n", "\n> "), ""]
    moved = r.get("moved") or {}
    runs = r.get("runs") or []
    lines += ["### Hardware seen moving", ""]
    if moved:
        expected = set(touches.get("devices") or [])
        for name, m in moved.items():
            flag = "" if not expected or name in expected else " — **not in `touches`**"
            lines.append(f"- `{name}`: {m.get('first')} → {m.get('last')} "
                         f"({m.get('changes')} changes){flag}")
    else:
        lines.append("- no catalog device changed")
    if runs:
        lines.append("- runs: " + ", ".join(f"`{x.get('plan')}` ({(x.get('uid') or '')[:8]})"
                                            for x in runs))
    lines += [f"- _{VISIBILITY_NOTE}_", ""]
    if actor.get("friction"):
        lines += ["### Friction", "", *[f"- {f}" for f in actor["friction"]], ""]
    lines += [f"_Wall time {r.get('wall_s', '?')} s._", ""]
    return lines


def write_report(root: Path, story, story_path: Path, results: list[dict]) -> dict:
    counts = Counter(r.get("outcome", "error") for r in results)
    passed, total = counts.get("passed", 0), len(results)
    first = results[0] if results else {}
    lf = first.get("lightfall") or {}
    cost = sum((r.get(k) or {}).get("metrics", {}).get("cost_usd", 0)
               for r in results for k in ("actor", "assistant", "verifier"))
    lines = [f"# Story: {story.title}", "",
             f"**{passed}/{total} passed**"
             + (f" — {', '.join(f'{k} {v}' for k, v in sorted(counts.items()) if k != 'passed')}"
                if len(counts) > 1 or not passed else ""), "",
             f"- File: `{story_path.name}` (hash `{first.get('hash', '?')}`)",
             f"- Lightfall: {lf.get('version', '?')} ({lf.get('commit', '?')})",
             f"- Mode: {'injected assistant' if first.get('inject') else story.driver}"
             + (f"; {first.get('host')}, the session's own sign-in"
                if first.get("live") else f"; sim role {story.sim.role}")
             + f"; tags {', '.join(story.tags) or '—'}",
             f"- Total cost: ${cost:.3f}"]
    if first.get("ignored_sim"):
        lines.append("- Not applied in a live run: " + ", ".join(first["ignored_sim"]))
    lines.append("")
    if total > 1:
        lines += ["| run | seed | outcome | wall s |", "|---|---|---|---|"]
        lines += [f"| {i} | {r.get('seed') or '—'} | {r.get('outcome')} | {r.get('wall_s', '?')} |"
                  for i, r in enumerate(results, 1)]
        lines.append("")
    lines += ["## The story", "", story.story.strip(), ""]
    if story.expect:
        lines += ["Expected:", "", *[f"- {e}" for e in story.expect], ""]
    for i, r in enumerate(results, 1):
        lines += _run_section(i, r, story.touches.model_dump())
    (root / "report.md").write_text("\n".join(lines), encoding="utf-8")
    summary = {"passed": passed, "total": total, "outcomes": dict(counts), "cost_usd": cost}
    (root / "result.json").write_text(json.dumps({"story": story.title, **summary,
                                                  "runs": results}, indent=1, default=str),
                                      encoding="utf-8")
    return summary
