"""Story results: index, summaries, statistics, compare, friction backlog, digest merge."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lightfall.stories import friction, results
from lightfall.stories.digest import digest_groups, parse_digest


def _run(root: Path, inv: str, i: int, *, story="s.story.yaml", title="S", outcome="passed",
         model="sonnet", version="1.0", verdicts=(), friction_lines=(), cost=0.1,
         started="2026-12-01T10", inject=False, story_id=None):
    d = root / inv / f"run-{i:02d}"
    d.mkdir(parents=True)
    agent = {"agent": "story-actor", "model": model}
    run = {"story": title, "file": f"/x/{story}", "started": started, "outcome": outcome,
           "lightfall": {"version": version, "commit": "abc"}, "inject": inject,
           "verdicts": [{"expect": e, "verdict": v} for e, v in verdicts],
           ("assistant" if inject else "actor"): {"agent": agent,
                                                  "metrics": {"cost_usd": cost},
                                                  "friction": list(friction_lines)},
           "wall_s": 30}
    if story_id:
        run["story_id"] = story_id
    (d / "result.json").write_text(json.dumps(run), encoding="utf-8")


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "results"
    for i, (m, o) in enumerate([("sonnet", "passed"), ("sonnet", "passed"),
                                ("sonnet", "failed"), ("opus", "passed")], 1):
        _run(root, f"inv{i}", 1, model=m, outcome=o, started=f"2026-12-0{i}",
             verdicts=[("A moved", "pass" if o == "passed" else "fail"), ("B ok", "pass")],
             friction_lines=['The "All" tab was not selected; clicked it',
                             "**Device filter:** Enter closed the dialog"])
    _run(root, "inv9", 1, story="t.story.yaml", title="T", outcome="not_applicable")
    return root


def test_load_results_reads_each_run_and_groups_old_records(tree):
    recs = results.load_results(tree)
    assert len(recs) == 5 and recs[0].started <= recs[-1].started
    assert {r.story_key for r in recs} == {"s", "t"}
    assert recs[0].model == "sonnet" and recs[0].friction


def test_wilson_bounds():
    assert results.wilson(0, 0) == (0.0, 1.0)
    lo, hi = results.wilson(0, 5)
    assert lo == 0.0 and 0.3 < hi < 0.4
    lo, hi = results.wilson(5, 5)
    assert 0.6 < lo < 0.7 and hi == 1.0
    lo, hi = results.wilson(3, 5)
    assert lo < 0.6 < hi


def test_fisher_known_values():
    assert results.fisher_exact(0, 5, 5, 0) == pytest.approx(0.00794, abs=1e-4)
    assert results.fisher_exact(2, 3, 3, 2) == pytest.approx(1.0)
    assert results.fisher_exact(1, 9, 11, 3) == pytest.approx(0.002759, abs=1e-5)


def test_summary_by_model_skips_not_applicable(tree):
    rows = results.summarize(results.load_results(tree), ("story", "model"))
    got = {(r.group, r.passed, r.total) for r in rows}
    assert got == {(("s", "opus"), 1, 1), (("s", "sonnet"), 2, 3)}
    md = results.summary_markdown(rows, ("story", "model"))
    assert "| S | sonnet | 2/3 |" in md


def test_compare_flags_real_changes_only(tmp_path):
    root = tmp_path / "r"
    for i in range(5):
        _run(root, f"a{i}", 1, model="sonnet", outcome="failed", verdicts=[("A", "fail")],
             started=f"2026-12-01T0{i}")
        _run(root, f"b{i}", 1, model="opus", outcome="passed", verdicts=[("A", "pass")],
             started=f"2026-12-02T0{i}")
    for i in range(5):
        _run(root, f"c{i}", 1, story="u.story.yaml", title="U", model="sonnet",
             outcome="passed" if i < 2 else "failed", started=f"2026-12-03T0{i}")
        _run(root, f"d{i}", 1, story="u.story.yaml", title="U", model="opus",
             outcome="passed" if i < 3 else "failed", started=f"2026-12-04T0{i}")
    changes = results.compare(results.load_results(root), "model", "sonnet", "opus")
    flagged = [(c.title, c.expectation) for c in changes if c.flagged]
    assert flagged == [("S", None), ("S", "A")]
    assert any(c.title == "U" and not c.flagged for c in changes)


def test_cli_summary_and_compare(tree, capsys):
    from lightfall.stories.__main__ import main

    assert main(["summary", "--results", str(tree), "--by", "model"]) == 0
    out = capsys.readouterr().out
    assert "| sonnet | 2/3 |" in out and "| opus | 1/1 |" in out
    assert main(["compare", "--results", str(tree), "--model", "sonnet"]) == 2


def test_friction_groups_by_label_and_named_control(tree, tmp_path):
    groups = friction.group(friction.collect(results.load_results(tree)))
    assert {(g.key, g.count) for g in groups} == {("all tab", 4), ("device filter", 4)}
    md = friction.backlog_markdown(groups)
    assert "## all tab (4)" in md and "[run](file://" in md
    path = friction.write_backlog(groups, tmp_path / "out" / "friction.md")
    assert path.read_text(encoding="utf-8").startswith("# Friction backlog")


@pytest.mark.parametrize("text, key", [
    ("**Waiting:** the first wait timed out", "waiting"),
    ("The Devices panel opened on the Favorites tab", "favorites tab"),
    ("`check` was refused on the row", "other"),
    ("I clicked 'Choose motor' twice", "choose motor"),
    ("Nothing in particular", "other"),
])
def test_friction_keys(text, key):
    assert friction.key_of(text) == key


def test_digest_merges_keep_counts_and_ignore_invented_keys(tree):
    groups = friction.group(friction.collect(results.load_results(tree)))
    answer = json.dumps({"groups": [
        {"key": "device picker", "from": ["all tab", "device filter", "made up"],
         "summary": "The device picker is hard to operate."}]})
    merged = digest_groups(groups, run=lambda prompt: answer)
    assert [(g.key, g.count, g.summary) for g in merged] == [
        ("device picker", 8, "The device picker is hard to operate.")]
    assert digest_groups(groups, run=lambda p: "no json") == groups
    merges, _ = parse_digest('{"groups": [{"key": "x", "from": ["nope"]}]}', {"a"})
    assert merges == {}


def test_insights_markdown(tree):
    from lightfall.ui.panels.stories.insights_view import friction_markdown, summary_markdown

    recs = results.load_results(tree)
    md = summary_markdown([r for r in recs if r.story_key == "s"])
    assert "By version and model" in md and "| A moved | 3/4 |" in md
    assert "## all tab (4)" in friction_markdown(recs)
    assert summary_markdown([]) == "No results for this story yet."
