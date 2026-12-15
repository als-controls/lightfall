"""lightfall_propose_work: validate the envelope, one card, a grant only on Approve."""
from __future__ import annotations

import asyncio
import functools
import json
from types import SimpleNamespace

import pytest

from lightfall.agents import work_tools
from lightfall.agents.tooling import tool_id


class Motor:
    def __init__(self, position=5.0, limits=(0.0, 100.0)):
        self.position = position
        self.limits = limits


class Signal:
    def __init__(self, value=1):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


class Catalog:
    def __init__(self, devices, connected=True):
        self.devices = devices
        self.is_connected = connected

    def get_device_by_name(self, name):
        if name not in self.devices:
            return None
        return SimpleNamespace(ophyd_device=self.devices[name])


class Registry:
    plan_names = ["scan", "count"]

    def get_plan(self, name):
        return object() if name in self.plan_names else None


class PM:
    def __init__(self, answer=(True, "")):
        self.answer = answer
        self.views = []
        self.grants = []

    async def request_work_approval(self, view):
        self.views.append(view)
        return self.answer

    def set_grant(self, grant):
        self.grants.append(grant)


DEVICES = {
    "sample_x": Motor(5.0, (0.0, 100.0)),
    "free": Motor(1.0, (0.0, 0.0)),
    "offline": None,
    "blind": Motor(None),
    "det_gain": Signal(2),
    "readonly": SimpleNamespace(get=lambda: 1),
    "fast_shutter": Motor(),
}
ENVELOPE = {
    "motors": [{"name": "sample_x", "around_current": {"minus": 2, "plus": 3}, "max_moves": 6}],
    "settings": [{"name": "det_gain", "values": [1, 2, 4], "max_sets": 2}],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "max_minutes": 20,
}


def _inspect(raw, catalog=None):
    return work_tools.inspect_envelope(raw, catalog or Catalog(DEVICES), Registry())


def _propose(pm, envelope=ENVELOPE, denial=lambda plans: None, **overrides):
    server = work_tools.create_work_tools_server(
        permission_manager=pm, agent_name=lambda: "Assistant", inspect=_inspect,
        denial=denial)
    args = {"title": "Align sample", "summary": "Centre the sample on the beam.",
            "steps": ["Step sample_x across the beam", "Scan", "Move to the peak"],
            "envelope": envelope, **overrides}
    result = asyncio.run(server.tools[0].handler(args))
    return result, result["content"][0]["text"]


def test_inspect_resolves_relative_bounds_and_builds_rows():
    found = _inspect(ENVELOPE)
    assert found["envelope"]["motors"] == [
        {"name": "sample_x", "min": 3.0, "max": 8.0, "max_moves": 6}]
    assert found["motors"] == [{
        "name": "sample_x", "now": 5.0, "min": 3.0, "max": 8.0, "limits": [0.0, 100.0],
        "max_travel": 3.0, "max_moves": 6}]
    assert found["settings"] == [
        {"name": "det_gain", "now": "2", "allowed": found["settings"][0]["allowed"],
         "max_sets": 2}]
    assert found["plans"] == [{"plan_name": "scan", "max_runs": 1}]
    assert found["warnings"] == ["sample_x: the range comes close to a limit"]  # 3 of 100


def _motor(**kw):
    return {"motors": [{"name": "sample_x", "max_moves": 1, **kw}], "max_minutes": 5}


@pytest.mark.parametrize("envelope, fragment", [
    ("nope", "must be an object"),
    ({"motors": ["sample_x"], "max_minutes": 5}, "list of objects"),
    ({"motors": [{"name": "ghost", "min": 0, "max": 1, "max_moves": 1}], "max_minutes": 5},
     "'ghost' is not in the device catalog"),
    ({"motors": [{"name": "offline", "min": 0, "max": 1, "max_moves": 1}], "max_minutes": 5},
     "no hardware connection"),
    ({"motors": [{"name": "blind", "min": 0, "max": 1, "max_moves": 1}], "max_minutes": 5},
     "position cannot be read"),
    ({"motors": [{"name": "fast_shutter", "min": 0, "max": 1, "max_moves": 1}],
      "max_minutes": 5}, "shutter"),
    (_motor(min=-1, max=5), "outside its limits 0 to 100"),
    (_motor(min=0, max=101), "outside its limits"),
    (_motor(min=1, max=2, around_current={"minus": 1, "plus": 1}), "either"),
    (_motor(around_current={"minus": -1, "plus": 1}), "at least 0"),
    (_motor(around_current={"minus": 1}), "exactly 'minus' and 'plus'"),
    (_motor(), "sample_x.min must be a finite number"),
    ({"motors": [{"name": "sample_x", "min": 1, "max": 2}], "max_minutes": 5}, "max_moves"),
    (_motor(min=1, max=2) | {"max_minutes": 500}, "between 1 and 120"),
    ({"settings": [{"name": "readonly", "values": [1], "max_sets": 1}], "max_minutes": 5},
     "cannot be set"),
    ({"plans": [{"plan_name": "wander", "max_runs": 1}], "max_minutes": 5},
     "not registered; registered plans: scan, count"),
    ({"max_minutes": 5}, "envelope is empty"),
])
def test_inspect_rejects(envelope, fragment):
    found = _inspect(envelope)
    assert fragment in found["error"], found


def test_inspect_needs_a_connected_catalog_and_never_raises():
    assert "not connected" in _inspect(ENVELOPE, Catalog(DEVICES, connected=False))["error"]

    class Broken:
        is_connected = True

        def get_device_by_name(self, name):
            raise RuntimeError("backend gone")

    assert "could not be checked: backend gone" in _inspect(ENVELOPE, Broken())["error"]


def test_inspect_warnings():
    found = _inspect({"motors": [
        {"name": "sample_x", "min": 1, "max": 70, "max_moves": 60},
        {"name": "free", "min": 0, "max": 2, "max_moves": 1}],
        "plans": [{"plan_name": "count", "max_runs": 1}], "max_minutes": 5})
    text = " | ".join(found["warnings"])
    assert "sample_x: the range comes close to a limit" in text
    assert "sample_x: may travel 65, more than half" in text
    assert "sample_x: up to 60 moves" in text
    assert "free reports no soft limits" in text
    only_plans = _inspect({"plans": [{"plan_name": "count", "max_runs": 1}], "max_minutes": 5})
    assert "No motors are listed" in only_plans["warnings"][0]


def test_approve_installs_a_grant_with_absolute_numbers():
    pm = PM()
    result, text = _propose(pm)
    data = json.loads(text)
    assert not result.get("is_error") and data["approved"] is True
    assert data["envelope"]["motors"][0] == {
        "name": "sample_x", "min": 3.0, "max": 8.0, "max_moves": 6}
    [view] = pm.views
    assert view["title"] == "Align sample" and len(view["steps"]) == 3
    assert view["agent"] == "Assistant" and view["motors"][0]["now"] == 5.0
    [grant] = pm.grants
    assert grant.title == "Align sample" and grant.active() and grant.view is view
    assert grant.envelope.motors[0].max == 8.0 and grant.envelope.max_minutes == 20


def test_decline_returns_the_reason_and_installs_nothing():
    pm = PM((False, "range too wide,\nuse ±1"))
    result, text = _propose(pm)
    assert result["is_error"] and "Not approved: range too wide,use ±1." in text
    assert pm.grants == []
    result, text = _propose(PM((False, "")))
    assert "Not approved: the user declined." in text


def test_invalid_proposals_show_no_card():
    pm = PM()
    for kwargs, fragment in [
        ({"envelope": _motor(min=-5, max=5)}, "outside its limits"),
        ({"steps": []}, "steps must be"),
        ({"steps": ["ok", ""]}, "steps must be"),
        ({"steps": ["s"] * 31}, "steps must be"),
        ({"title": "  "}, "title and a summary"),
        ({"summary": ""}, "title and a summary"),
    ]:
        result, text = _propose(pm, **kwargs)
        assert result["is_error"] and fragment in text, kwargs
    assert pm.views == [] and pm.grants == []


def test_denied_sessions_and_missing_manager_are_refused():
    pm = PM()
    seen = []

    def denial(plans):
        seen.append(plans)
        return "Permission denied: DEVICE_CONTROL required."

    result, text = _propose(pm, denial=denial)
    assert result["is_error"] and "DEVICE_CONTROL" in text and pm.views == []
    _propose(pm, envelope=_motor(min=1, max=2), denial=denial)
    assert seen == [True, False]
    result, text = _propose(None)
    assert result["is_error"] and "cannot ask the user" in text


def test_card_text_is_made_plain():
    pm = PM()
    _propose(pm, title="Align‮ sample\n", steps=["one\ntwo"])
    assert pm.views[0]["title"] == "Align sample" and pm.views[0]["steps"] == ["onetwo"]


def test_default_denial_checks_device_control_then_scan_run(monkeypatch):
    from lightfall.auth import engine_guard

    asked = []

    def fake(permission_name="SCAN_RUN"):
        asked.append(permission_name)
        return None

    monkeypatch.setattr(engine_guard, "agent_denial", fake)
    assert work_tools.default_denial(False) is None and asked == ["DEVICE_CONTROL"]
    assert work_tools.default_denial(True) is None
    assert asked == ["DEVICE_CONTROL", "DEVICE_CONTROL", "SCAN_RUN"]
    monkeypatch.setattr(engine_guard, "agent_denial", lambda name="SCAN_RUN": f"no {name}")
    assert work_tools.default_denial(True) == "no DEVICE_CONTROL"


def test_tool_is_named_allowed_and_self_asking():
    from lightfall.claude.permission_manager import PermissionManager

    assert work_tools.WORK_ALLOWED_TOOLS == [tool_id("work", "lightfall_propose_work")]
    assert PermissionManager().is_auto_approved(work_tools.WORK_ALLOWED_TOOLS[0])
    server = work_tools.create_work_tools_server(
        permission_manager=None, agent_name=lambda: "a",
        inspect=functools.partial(work_tools.inspect_envelope))
    assert [t.name for t in server.tools] == ["lightfall_propose_work"]
