"""Envelope parsing and the grant's checks (the plan-then-approve boundary)."""
from __future__ import annotations

import pytest

from lightfall.agents.work_grant import Covered, Envelope, EnvelopeError, Grant, NotCovered

RAW = {
    "motors": [{"name": "sample_x", "min": -1.0, "max": 10.0, "max_moves": 2}],
    "settings": [
        {"name": "det_gain", "values": [1, 2, "high"], "max_sets": 1},
        {"name": "det_exposure", "min": 0.1, "max": 2.0, "max_sets": 3},
    ],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "max_minutes": 10,
}


def grant(raw=RAW, **kw):
    return Grant(Envelope.from_dict(raw), **kw)


def preview(*moves, **kw):
    return {"error": None, "truncated": False,
            "moves": [{"device": d, "target_range": [lo, hi], "violations": [],
                       "violation_count": 0} for d, lo, hi in moves], **kw}


# --- parsing ------------------------------------------------------------------

def test_round_trip():
    env = Envelope.from_dict(RAW)
    assert Envelope.from_dict(env.to_dict()) == env


@pytest.mark.parametrize("raw, fragment", [
    ("nope", "must be an object"),
    ({"max_minutes": 5}, "empty"),
    ({**RAW, "extra": 1}, "unknown field"),
    ({**RAW, "motors": {}}, "must be a list"),
    ({**RAW, "motors": [{"name": "m", "min": 2, "max": 1, "max_moves": 1}]}, "above max"),
    ({**RAW, "motors": [{"name": "m", "min": 0, "max": 1}]}, "max_moves is required"),
    ({**RAW, "motors": [{"name": "m", "min": 0, "max": 1, "max_moves": 0}]}, "at least 1"),
    ({**RAW, "motors": [{"name": "m", "min": 0, "max": 1, "max_moves": True}]}, "at least 1"),
    ({**RAW, "motors": [{"name": "m", "min": "0", "max": 1, "max_moves": 1}]}, "finite number"),
    ({**RAW, "motors": [{"name": "m", "min": float("nan"), "max": 1, "max_moves": 1}]},
     "finite number"),
    ({**RAW, "motors": [{"name": "", "min": 0, "max": 1, "max_moves": 1}]}, "non-empty"),
    ({**RAW, "motors": RAW["motors"] * 2}, "more than once"),
    ({**RAW, "motors": [{"name": "m", "min": 0, "max": 1, "max_moves": 1, "x": 1}]},
     "unknown field"),
    ({**RAW, "settings": [{"name": "s", "max_sets": 1}]}, "either 'values' or"),
    ({**RAW, "settings": [{"name": "s", "values": [1], "min": 0, "max": 1, "max_sets": 1}]},
     "either 'values' or"),
    ({**RAW, "settings": [{"name": "s", "values": [], "max_sets": 1}]}, "non-empty list"),
    ({**RAW, "plans": [{"plan_name": "scan"}]}, "max_runs is required"),
    ({**RAW, "max_minutes": 0}, "between 1 and"),
    ({**RAW, "max_minutes": 121}, "between 1 and"),
    ({k: v for k, v in RAW.items() if k != "max_minutes"}, "finite number"),
    ({**RAW, "motors": [{"name": "fast_shutter", "min": 0, "max": 1, "max_moves": 1}]},
     "shutter, valve"),
    ({**RAW, "settings": [{"name": "detector_hv", "values": [1], "max_sets": 1}]},
     "shutter, valve"),
])
def test_bad_envelopes_are_refused(raw, fragment):
    with pytest.raises(EnvelopeError, match=fragment):
        Envelope.from_dict(raw)


# --- moves --------------------------------------------------------------------

def test_move_inside_and_at_the_edges_is_covered():
    g = grant()
    for pos in (-1.0, 0, 10.0, 10.0 + 1e-12):
        assert g.check_move("sample_x", pos) == Covered("move", "sample_x")


@pytest.mark.parametrize("name, pos, fragment", [
    ("sample_x", 10.001, "approved up to 10"),
    ("sample_x", -1.5, "approved down to -1"),
    ("sample_y", 0.0, "not in the approved work"),
    ("sample_x", "3", "not a number"),
    ("sample_x", True, "not a number"),
    ("sample_x", float("inf"), "not a number"),
    ("sample_x", None, "not a number"),
])
def test_move_outside_is_not_covered(name, pos, fragment):
    decision = grant().check_move(name, pos)
    assert isinstance(decision, NotCovered) and fragment in decision.reason


def test_move_counter_runs_out_only_when_consumed():
    g = grant()
    for _ in range(5):
        assert isinstance(g.check_move("sample_x", 1), Covered)  # checking is free
    g.consume(Covered("move", "sample_x"))
    g.consume(Covered("move", "sample_x"))
    decision = g.check_move("sample_x", 1)
    assert isinstance(decision, NotCovered) and "all 2 approved moves" in decision.reason


# --- settings -----------------------------------------------------------------

def test_settings_values_and_ranges():
    g = grant()
    assert isinstance(g.check_set("det_gain", 2), Covered)
    assert isinstance(g.check_set("det_gain", 2.0), Covered)
    assert isinstance(g.check_set("det_gain", "high"), Covered)
    assert isinstance(g.check_set("det_exposure", 0.1), Covered)
    for name, value in (("det_gain", 3), ("det_gain", "HIGH"), ("det_gain", True),
                        ("det_exposure", 2.5), ("det_exposure", "1"), ("det_exposure", True),
                        ("other", 1)):
        assert isinstance(g.check_set(name, value), NotCovered), (name, value)
    g.consume(Covered("set", "det_gain"))
    assert "all 1 approved changes" in g.check_set("det_gain", 1).reason


def test_boolean_values_only_match_booleans():
    g = grant({"settings": [{"name": "led", "values": [True], "max_sets": 2}],
               "max_minutes": 5})
    assert isinstance(g.check_set("led", True), Covered)
    assert isinstance(g.check_set("led", 1), NotCovered)
    assert isinstance(g.check_set("led", False), NotCovered)


# --- plans --------------------------------------------------------------------

def test_plan_inside_the_envelope_is_covered():
    g = grant()
    assert g.check_plan("scan", preview(("sample_x", -1, 5))) == Covered("plan", "scan")
    assert g.check_plan("scan", preview()) == Covered("plan", "scan")  # a count: no moves


@pytest.mark.parametrize("name, pv, fragment", [
    ("count", preview(), "not in the approved work"),
    ("scan", preview(("sample_x", -1, 11)), "approved -1 to 10"),
    ("scan", preview(("sample_y", 0, 1)), "moves sample_y"),
    ("scan", preview(("fast_shutter", 0, 1)), "always asks"),
    ("scan", preview(("sample_x", None, 5)), "not numeric"),
    ("scan", preview(error="boom"), "failed its preview"),
    ("scan", preview(truncated=True), "too long"),
    ("scan", {"error": None}, "could not be previewed"),
    ("scan", None, "could not be previewed"),
    ("scan", {"error": None, "truncated": False, "moves": [
        {"device": "sample_x", "target_range": [0, 1], "violation_count": 2}]}, "past its limits"),
])
def test_plan_outside_is_not_covered(name, pv, fragment):
    decision = grant().check_plan(name, pv)
    assert isinstance(decision, NotCovered) and fragment in decision.reason


def test_plan_runs_run_out():
    g = grant()
    g.consume(Covered("plan", "scan"))
    assert "all 1 approved runs" in g.plan_bound("scan").reason
    assert isinstance(g.check_plan("scan", preview()), NotCovered)


# --- lifetime -----------------------------------------------------------------

def test_expiry_ends_the_grant():
    g = grant(started=1000.0)
    assert isinstance(g.check_move("sample_x", 1, now=1000.0 + 599), Covered)
    late = g.check_move("sample_x", 1, now=1000.0 + 601)
    assert isinstance(late, NotCovered) and "time limit" in late.reason
    assert g.ended == "its time limit passed"
    # Once ended it stays ended, even if asked with an earlier clock.
    assert isinstance(g.check_move("sample_x", 1, now=1000.0), NotCovered)


def test_ended_grant_covers_nothing_and_keeps_its_first_reason():
    g = grant()
    assert g.end("the turn finished") is True
    assert g.end("revoked") is False
    for decision in (g.check_move("sample_x", 1), g.check_set("det_gain", 1),
                     g.check_plan("scan", preview())):
        assert isinstance(decision, NotCovered) and "the turn finished" in decision.reason


def test_usage_text():
    g = grant(started=1000.0)
    g.consume(Covered("move", "sample_x"))
    assert g.usage_text(now=1000.0) == "1 of 2 moves, 0 of 4 changes, 0 of 1 runs, 10 min left"
    assert g.usage_text(now=1000.0 + 570).endswith("30 s left")
    g.end("revoked")
    assert g.usage_text().endswith("Ended: revoked")
