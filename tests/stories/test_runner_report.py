"""Outcome rules, the Markdown report and the CLI (no agents, no tokens)."""

import json
import textwrap

from lightfall.stories.__main__ import main
from lightfall.stories.model import load_story
from lightfall.stories.report import write_report
from lightfall.stories.runner import outcome

STORY = textwrap.dedent("""
    title: Set a device position
    story: Open Devices and set sample_lift to 1200.
    expect: [sample_lift ends at 1200.]
    touches: {devices: [sample_lift]}
""")


def _story(tmp_path):
    p = tmp_path / "set.story.yaml"
    p.write_text(STORY, encoding="utf-8")
    return p


def _result(**kw):
    base = {"story": "Set a device position", "hash": "abc", "seed": "a", "outcome": "passed",
            "lightfall": {"version": "0.4.1", "commit": "deadbeef"},
            "actor": {"steps": ["opened Devices", "set sample_lift"], "friction": ["none found"],
                      "metrics": {"turns": 7, "cost_usd": 0.12},
                      "agent": {"agent": "story-actor", "scope": "core", "backend": "claude-code",
                                "model": "sonnet", "source": {"model": "spec"}}},
            "verdicts": [{"expect": "sample_lift ends at 1200.", "verdict": "pass",
                          "evidence": ["read_device sample_lift=1200.0"], "reasoning": "ok"}],
            "checks": [], "moved": {"sample_lift": {"first": 0.0, "last": 1200.0, "changes": 3},
                                    "M111_pitch": {"first": 1, "last": 2, "changes": 1}},
            "runs": [], "wall_s": 42.0}
    base.update(kw)
    return base


def test_outcome_rules():
    assert outcome(_result()) == "passed"
    assert outcome(_result(verdicts=[{"verdict": "unclear"}])) == "failed"
    assert outcome(_result(checks=[{"passed": False}])) == "failed"
    assert outcome(_result(not_applicable="no stage")) == "not_applicable"


def test_report_sections_and_kn_table(tmp_path):
    p = _story(tmp_path)
    story = load_story(p)
    results = [_result(), _result(seed="b", outcome="failed",
                                  verdicts=[{"expect": "x", "verdict": "fail",
                                             "evidence": [], "reasoning": "no"}])]
    summary = write_report(tmp_path, story, p, results)
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert summary["passed"] == 1 and summary["total"] == 2
    assert "**1/2 passed**" in text and "| 2 | b | failed |" in text
    assert "### Expectations" in text and "**pass**" in text
    assert "### Hardware seen moving" in text and "M111_pitch" in text
    assert "not in `touches`" in text  # M111_pitch was not expected
    assert "story-actor (core)" in text and "sonnet (spec)" in text
    assert "UI bound straight to a PV" in text
    assert json.loads((tmp_path / "result.json").read_text())["total"] == 2


def test_cli_validate_and_schema(tmp_path, capsys):
    _story(tmp_path)
    (tmp_path / "bad.story.yaml").write_text("title: no story\n", encoding="utf-8")
    assert main(["validate", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "ok    " in out and "error " in out
    assert main(["schema"]) == 0
    assert '"expect"' in capsys.readouterr().out
