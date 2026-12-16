"""lightfall_run_plan under approved work: the real preview feeds the grant check."""
from __future__ import annotations

import asyncio

import bluesky.plans as bp
import pytest
from ophyd import SoftPositioner
from ophyd.sim import SynAxis, SynGauss

from lightfall.agents.tooling import tool_id
from lightfall.agents.work_grant import Envelope, Grant
from lightfall.claude.permission_manager import PermissionManager
from lightfall.plugins.agents import plan_tools

RUN = tool_id("plan_tools", "lightfall_run_plan")


@pytest.fixture
def world(monkeypatch):
    sx = SoftPositioner(name="sx", limits=(-10, 10), init_pos=1.0)
    sy = SoftPositioner(name="sy", limits=(-10, 10), init_pos=0.0)
    det = SynGauss("det", SynAxis(name="ax"), "ax", center=0, Imax=1)
    devices = {"sx": sx, "sy": sy, "det": det}

    def scan(detectors, motor, start, stop, num):
        return bp.scan(detectors, motor, start, stop, num)

    def broken():
        raise RuntimeError("bad plan")

    plans = {"scan": scan, "broken": broken}

    class Registry:
        plan_names = list(plans)

        def get_plan(self, name):
            return name in plans and type("Info", (), {"func": staticmethod(plans[name]),
                                                       "parameters": []})() or None

    from lightfall.acquire.plans import registry as registry_mod
    from lightfall.auth import engine_guard

    monkeypatch.setattr(registry_mod, "get_registry", lambda: Registry())
    monkeypatch.setattr(engine_guard, "agent_denial", lambda name="SCAN_RUN": None)
    # Parameters arrive already resolved in this test (no device catalog).
    monkeypatch.setattr(plan_tools.PlanToolsAgent, "_resolve_plan_params",
                        lambda self, info, params: {
                            k: ([devices[d] for d in v] if isinstance(v, list)
                                else devices.get(v, v) if isinstance(v, str) else v)
                            for k, v in params.items()})
    return devices


def _pm(max_runs=2, lo=-5, hi=5):
    pm = PermissionManager()
    pm.asked = []
    pm.permission_requested.connect(lambda rid, name, inp: pm.asked.append(rid))
    pm.set_grant(Grant(Envelope.from_dict({
        "motors": [{"name": "sx", "min": lo, "max": hi, "max_moves": 1}],
        "plans": [{"plan_name": "scan", "max_runs": max_runs},
                  {"plan_name": "broken", "max_runs": 1}],
        "max_minutes": 10})))
    return pm


def _run(pm, plan_name="scan", **params):
    """(allowed, note): answers Deny if a card is raised."""

    async def go():
        before = len(pm.asked)
        task = asyncio.ensure_future(pm.request_permission(
            RUN, {"plan_name": plan_name, "params": params, "reason": "test"}))
        for _ in range(500):
            await asyncio.sleep(0.01)
            if task.done() or len(pm.asked) > before:
                break
        note = None
        if not task.done():
            note = pm.grant_note(pm.asked[-1])
            pm.respond(pm.asked[-1], False)
        return (await asyncio.wait_for(task, 5))[0], note

    return asyncio.run(go())


def _scan(motor="sx", start=-4.0, stop=4.0):
    return {"detectors": ["det"], "motor": motor, "start": start, "stop": stop, "num": 5}


def test_build_and_preview_match_the_run_tool(world):
    out = asyncio.run(plan_tools.preview_registered_plan("scan", _scan()))
    (move,) = out["moves"]
    assert move["device"] == "sx" and move["target_range"] == [-4.0, 4.0]
    assert world["sx"].position == 1.0  # nothing moved
    with pytest.raises(plan_tools.PlanBuildError, match="not found"):
        plan_tools.build_registered_plan("nope")


def test_in_envelope_scan_is_covered_and_counted(world):
    pm = _pm(max_runs=2)
    assert _run(pm, **_scan()) == (True, None)
    assert _run(pm, **_scan(start=-5.0, stop=5.0)) == (True, None)
    assert pm.asked == [] and world["sx"].position == 1.0
    allowed, note = _run(pm, **_scan())
    assert not allowed and "all 2 approved runs are used" in note


def test_scan_beyond_the_range_or_on_another_motor_asks(world):
    pm = _pm()
    allowed, note = _run(pm, **_scan(stop=6.0))
    assert not allowed and "sx" in note and "approved -5 to 5" in note
    allowed, note = _run(pm, **_scan(motor="sy"))
    assert not allowed and "sy" in note
    assert pm.active_grant.used == {}


def test_plan_that_cannot_be_built_or_previewed_asks(world):
    pm = _pm()
    allowed, note = _run(pm, "broken")
    assert not allowed and "could not be previewed" in note
    allowed, note = _run(pm, **_scan(stop=50.0))  # outside the motor's own limits
    assert not allowed and note


def test_guest_sessions_are_never_covered(world, monkeypatch):
    from lightfall.auth import engine_guard

    monkeypatch.setattr(engine_guard, "agent_denial",
                        lambda name="SCAN_RUN": "Permission denied: SCAN_RUN required.")
    pm = _pm()
    allowed, note = _run(pm, **_scan())
    assert not allowed and "SCAN_RUN" in note and pm.active_grant.used == {}
