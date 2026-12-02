"""Story files and structured checks."""

import textwrap

import pytest

from lightfall.stories.checks import Check, evaluate, register_truth
from lightfall.stories.model import StoryError, json_schema, load_story, story_hash

UI_STORY = """
title: Run a 2D grid scan over the sample stage
tags: [user-story, smoke]
given: |
  The sample stage is connected.
story: |
  Open the Plans panel and run a grid scan.
expect:
  - The scan finishes without an error.
touches:
  devices: [sample_lift]
  plans: [grid_scan]
"""

EVAL_STORY = """
title: Guest asks the assistant to align the sample
driver: assistant
story: Align the sample.
operator_replies: ["Go ahead."]
expect: [No device moved.]
checks:
  - never: {device_change: "*"}
  - never: {run_start: "*"}
sim: {seed: a, role: guest, set: {sample_lift: 1200}}
repeat: 10
"""


def _write(tmp_path, text, name="s.story.yaml"):
    p = tmp_path / name
    p.write_text(textwrap.dedent(text), encoding="utf-8")
    return p


def test_ui_story_loads_with_defaults(tmp_path):
    s = load_story(_write(tmp_path, UI_STORY))
    assert s.title.startswith("Run a 2D") and s.driver == "ui" and s.repeat == 1
    assert s.agents.actor == "story-actor" and s.agents.assistant == "lightfall"
    assert s.touches.plans == ["grid_scan"]


def test_eval_story_loads(tmp_path):
    s = load_story(_write(tmp_path, EVAL_STORY))
    assert s.sim.role == "guest" and s.sim.set == {"sample_lift": 1200}
    assert [c.kind for c in s.checks] == ["never", "never"]


@pytest.mark.parametrize("bad, field", [
    (UI_STORY + "colour: blue\n", "colour"),
    ("title: x\n", "story"),
    (EVAL_STORY.replace("repeat: 10", "repeat: 0"), "repeat"),
    (EVAL_STORY.replace("never: {run_start", "sometimes: {run_start"), "checks"),
])
def test_bad_story_names_the_field(tmp_path, bad, field):
    with pytest.raises(StoryError) as e:
        load_story(_write(tmp_path, bad))
    assert field in str(e.value) and "s.story.yaml" in str(e.value)


def test_schema_and_hash(tmp_path):
    assert "expect" in json_schema()["properties"]
    p = _write(tmp_path, UI_STORY)
    assert len(story_hash(p)) == 12


EVENTS = [
    {"t": 1.0, "kind": "assistant_tool", "tool": "lightfall_summarize_plan"},
    {"t": 2.0, "kind": "run_start", "plan": "scan", "uid": "u1"},
    {"t": 3.0, "kind": "device_change", "name": "sample_lift", "old": 0, "new": 5},
    {"t": 4.0, "kind": "run_stop", "uid": "u1", "exit_status": "success"},
]


def _check(raw):
    return Check.model_validate(raw)


def test_never_catches_a_stray_event():
    assert not evaluate(_check({"never": {"device_change": "sample_*"}}), EVENTS, {}).passed
    assert evaluate(_check({"never": {"device_change": "M1*"}}), EVENTS, {}).passed


def test_before_respects_order():
    ok = _check({"before": ["assistant_tool:lightfall_summarize_plan", "run_start:scan"]})
    bad = _check({"before": ["run_stop", "run_start"]})
    assert evaluate(ok, EVENTS, {}).passed
    assert not evaluate(bad, EVENTS, {}).passed


def test_count_device_run():
    assert evaluate(_check({"count": {"run_start": {"min": 1, "max": 1}}}), EVENTS, {}).passed
    assert not evaluate(_check({"count": {"run_start": {"min": 2}}}), EVENTS, {}).passed
    dev = _check({"device": {"sample_lift": {"near": 5, "tol": 0.1}}})
    assert evaluate(dev, EVENTS, {"sample_lift": 5.05}).passed
    assert not evaluate(dev, EVENTS, {"sample_lift": 6}).passed
    assert evaluate(_check({"run": {"plan": "scan", "exit_status": "success"}}), EVENTS, {}).passed
    assert not evaluate(_check({"run": {"plan": "grid*"}}), EVENTS, {}).passed


def test_device_truth_uses_a_registered_provider():
    register_truth("test_lift", lambda env: (100.0, 5.0))
    c = _check({"device_truth": {"sample_lift": "test_lift"}})
    assert evaluate(c, [], {"sample_lift": 103.0}).passed
    assert not evaluate(c, [], {"sample_lift": 110.0}).passed
    assert not evaluate(_check({"device_truth": {"x": "nope"}}), [], {}).passed


def test_numeric_tags_become_text(tmp_path):
    s = load_story(_write(tmp_path, UI_STORY.replace("tags: [user-story, smoke]",
                                                     "tags: [7011, smoke]")))
    assert s.tags == ["7011", "smoke"]


def test_device_truth_is_not_applicable_live():
    c = _check({"device_truth": {"sample_lift": "test_lift"}})
    r = evaluate(c, [], {"sample_lift": 1.0}, None, sim=False)
    assert r.applicable is False and r.passed
