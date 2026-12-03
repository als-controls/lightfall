"""Story results as data: one record per run, k/n summaries with intervals, and
comparisons between two models, versions or agents (spec §12, phase 6).

Pure Python, no Qt. The Stories panel and ``python -m lightfall.stories summary|compare``
both read through here."""

from __future__ import annotations

import fnmatch
import json
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

UNKNOWN = "unknown"
KEYS = ("story", "model", "version", "agent")


@dataclass
class RunRecord:
    story_id: str
    title: str
    version: str
    model: str
    agent: str
    outcome: str  # passed | failed | aborted | error | not_applicable
    verdicts: list[dict] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    friction: list[str] = field(default_factory=list)
    cost: float = 0.0
    wall_s: float | None = None
    started: str = ""
    live: bool = False
    dir: Path | None = None
    file: str = ""
    hash: str = ""

    @property
    def story_key(self) -> str:
        """The story across checkouts: shared/plugin ids as they are, a path by its name."""
        if self.story_id.startswith(("content:", "plugin:")) or self.story_id == UNKNOWN:
            return self.story_id
        from lightfall.stories.sources import story_name

        return story_name(Path(self.story_id))

    def key(self, name: str) -> str:
        return {"story": self.story_key, "model": self.model, "version": self.version,
                "agent": self.agent}[name] or UNKNOWN


def _version(lf: dict) -> str:
    v, commit = str(lf.get("version") or ""), str(lf.get("commit") or "")
    if not v or ".dev" in v or v.startswith("0.0.0"):
        return commit or v or UNKNOWN
    return v


def _primary(run: dict) -> dict:
    """The agent the story is about: the actor, or the assistant for injected runs."""
    return (run.get("assistant") if run.get("inject") else run.get("actor")) or \
        run.get("actor") or run.get("assistant") or {}


def _record(run: dict, run_dir: Path) -> RunRecord:
    agent = _primary(run).get("agent") or {}
    cost = sum(float(((run.get(k) or {}).get("metrics") or {}).get("cost_usd") or 0.0)
               for k in ("actor", "assistant", "verifier"))
    sid = run.get("story_id") or (str(Path(run["file"]).resolve()) if run.get("file") else "")
    return RunRecord(
        story_id=sid or UNKNOWN, title=str(run.get("story") or ""),
        version=_version(run.get("lightfall") or {}),
        model=str(agent.get("model") or UNKNOWN), agent=str(agent.get("agent") or UNKNOWN),
        outcome=str(run.get("outcome") or "error"), verdicts=list(run.get("verdicts") or []),
        checks=list(run.get("checks") or []),
        friction=list((run.get("actor") or {}).get("friction") or []), cost=cost,
        wall_s=run.get("wall_s"), started=str(run.get("started") or ""),
        live=bool(run.get("live")), dir=run_dir, file=str(run.get("file") or ""),
        hash=str(run.get("hash") or ""))


_CACHE: dict[Path, tuple[float, list[RunRecord]]] = {}


def load_results(root: Path) -> list[RunRecord]:
    """Every run under *root* (``<invocation>/run-NN/result.json``, or the invocation's
    combined result.json when the per-run files are missing), oldest first. Cached on the
    root folder's mtime."""
    try:
        mtime = root.stat().st_mtime
    except OSError:
        return []
    cached = _CACHE.get(root)
    if cached and cached[0] == mtime:
        return list(cached[1])
    out: list[RunRecord] = []
    for inv in sorted(p for p in root.iterdir() if p.is_dir()):
        runs = sorted(inv.glob("run-*/result.json"))
        if runs:
            for f in runs:
                try:
                    out.append(_record(json.loads(f.read_text(encoding="utf-8")), f.parent))
                except (OSError, json.JSONDecodeError, KeyError, TypeError):
                    continue
            continue
        combined = inv / "result.json"
        try:
            data = json.loads(combined.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for i, run in enumerate(data.get("runs") or [], 1):
            out.append(_record(run, inv / f"run-{i:02d}"))
    out.sort(key=lambda r: r.started)
    _CACHE[root] = (mtime, out)
    return list(out)


def select(records: list[RunRecord], *, story: str | None = None,
           since: str | None = None) -> list[RunRecord]:
    out = records
    if story:
        out = [r for r in out if fnmatch.fnmatch(r.story_id, story)
               or fnmatch.fnmatch(r.title, story) or fnmatch.fnmatch(Path(r.file).name, story)]
    if since:
        out = [r for r in out if r.started >= since]
    return out


# --- statistics ---------------------------------------------------------------------------

Z90 = 1.6448536269514722


def wilson(k: int, n: int, z: float = Z90) -> tuple[float, float]:
    """The Wilson score interval for k successes in n trials (0..1)."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    lo = 0.0 if k == 0 else max(0.0, centre - half)
    hi = 1.0 if k == n else min(1.0, centre + half)
    return lo, hi


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact p for the 2x2 table [[a, b], [c, d]]."""
    n = a + b + c + d
    r1, c1 = a + b, a + c

    def prob(x: int) -> float:
        return (math.comb(r1, x) * math.comb(n - r1, c1 - x)) / math.comb(n, c1)

    lo, hi = max(0, c1 - (n - r1)), min(r1, c1)
    observed = prob(a)
    return min(1.0, sum(p for x in range(lo, hi + 1) if (p := prob(x)) <= observed * (1 + 1e-9)))


# --- summaries ----------------------------------------------------------------------------

@dataclass
class Row:
    group: tuple[str, ...]
    passed: int
    total: int
    low: float
    high: float
    median_cost: float
    median_wall: float | None
    title: str = ""

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


def _counted(r: RunRecord) -> bool:
    return r.outcome != "not_applicable"


def summarize(records: list[RunRecord], by: tuple[str, ...] = ("story", "model")) -> list[Row]:
    groups: dict[tuple[str, ...], list[RunRecord]] = {}
    for r in records:
        if _counted(r):
            groups.setdefault(tuple(r.key(k) for k in by), []).append(r)
    rows = []
    for key, rs in groups.items():
        k = sum(1 for r in rs if r.outcome == "passed")
        lo, hi = wilson(k, len(rs))
        walls = [float(r.wall_s) for r in rs if r.wall_s is not None]
        rows.append(Row(key, k, len(rs), lo, hi, statistics.median(r.cost for r in rs),
                        statistics.median(walls) if walls else None, rs[-1].title))
    rows.sort(key=lambda r: tuple(x.casefold() for x in r.group))
    return rows


def expectation_rates(records: list[RunRecord]) -> list[tuple[str, int, int]]:
    """(expectation, passed, judged) over the records, worst first."""
    counts: dict[str, list[int]] = {}
    for r in records:
        for v in r.verdicts:
            c = counts.setdefault(str(v.get("expect", "")), [0, 0])
            c[1] += 1
            c[0] += 1 if v.get("verdict") == "pass" else 0
    return sorted(((e, k, n) for e, (k, n) in counts.items()), key=lambda t: t[1] / t[2])


# --- comparisons --------------------------------------------------------------------------

@dataclass
class Change:
    story: str
    expectation: str | None  # None: the whole story
    a: tuple[int, int]
    b: tuple[int, int]
    p: float
    title: str = ""

    @property
    def flagged(self) -> bool:
        return self.p < 0.1

    @property
    def delta(self) -> float:
        ra = self.a[0] / self.a[1] if self.a[1] else 0.0
        rb = self.b[0] / self.b[1] if self.b[1] else 0.0
        return rb - ra


def compare(records: list[RunRecord], key: str, a: str, b: str) -> list[Change]:
    """Per story and per expectation: pass counts under *a* and *b* for *key*."""
    side = {a: [r for r in records if r.key(key) == a and _counted(r)],
            b: [r for r in records if r.key(key) == b and _counted(r)]}
    stories = sorted({r.story_key for rs in side.values() for r in rs})
    out: list[Change] = []
    for sid in stories:
        ra = [r for r in side[a] if r.story_key == sid]
        rb = [r for r in side[b] if r.story_key == sid]
        if not ra or not rb:
            continue
        title = (rb or ra)[-1].title
        ka, kb = (sum(1 for r in rs if r.outcome == "passed") for rs in (ra, rb))
        out.append(Change(sid, None, (ka, len(ra)), (kb, len(rb)),
                          fisher_exact(ka, len(ra) - ka, kb, len(rb) - kb), title))
        ea = {e: (k, n) for e, k, n in expectation_rates(ra)}
        eb = {e: (k, n) for e, k, n in expectation_rates(rb)}
        for e in sorted(set(ea) & set(eb)):
            (xa, na), (xb, nb) = ea[e], eb[e]
            out.append(Change(sid, e, (xa, na), (xb, nb),
                              fisher_exact(xa, na - xa, xb, nb - xb), title))
    out.sort(key=lambda c: (not c.flagged, c.p, -abs(c.delta)))
    return out


# --- formatting ---------------------------------------------------------------------------

def _pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def summary_markdown(rows: list[Row], by: tuple[str, ...]) -> str:
    head = [*by, "passed", "90% interval", "median cost", "median wall"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        cells = [r.title if k == "story" and r.title else g for k, g in zip(by, r.group, strict=True)]
        wall = f"{r.median_wall:.0f} s" if r.median_wall is not None else "—"
        lines.append("| " + " | ".join([*cells, f"{r.passed}/{r.total}",
                                        f"{_pct(r.low)}–{_pct(r.high)}",
                                        f"${r.median_cost:.2f}", wall]) + " |")
    return "\n".join(lines)


def compare_markdown(changes: list[Change], a: str, b: str) -> str:
    lines = [f"| story | expectation | {a} | {b} | p | |", "|---|---|---|---|---|---|"]
    for c in changes:
        lines.append(f"| {c.title or c.story} | {c.expectation or '(whole story)'} | "
                     f"{c.a[0]}/{c.a[1]} | {c.b[0]}/{c.b[1]} | {c.p:.3f} | "
                     f"{'**changed**' if c.flagged else ''} |")
    return "\n".join(lines)


def as_dicts(rows: list[Any]) -> list[dict]:
    from dataclasses import asdict

    return [asdict(r) for r in rows]
