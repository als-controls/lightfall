"""PermissionManager checks hardware calls against an approved work grant."""
from __future__ import annotations

import asyncio

from lightfall.agents.tooling import tool_id
from lightfall.agents.work_grant import Envelope, Grant
from lightfall.claude.permission_manager import STOP_AFTER_STEP_MESSAGE, PermissionManager

MOVE = tool_id("device_tools", "lightfall_move_motor")
SET = tool_id("device_tools", "lightfall_set_device")
RUN = tool_id("plan_tools", "lightfall_run_plan")
RAW = {
    "motors": [{"name": "sample_x", "min": 0, "max": 10, "max_moves": 2}],
    "settings": [{"name": "det_gain", "values": [1, 2], "max_sets": 1}],
    "plans": [{"plan_name": "scan", "max_runs": 1}],
    "max_minutes": 10,
}


def _pm(raw=RAW):
    pm = PermissionManager()
    pm.asked = []
    pm.changes = []
    pm.permission_requested.connect(lambda rid, name, inp: pm.asked.append((rid, name, inp)))
    pm.grant_changed.connect(pm.changes.append)
    if raw is not None:
        pm.set_grant(Grant(Envelope.from_dict(raw), title="t"))
    return pm


def _ask(pm, tool, tool_input, answer=None):
    """Run request_permission; if a card is raised, answer it with ``answer``."""

    async def run():
        before = len(pm.asked)
        task = asyncio.ensure_future(pm.request_permission(tool, tool_input))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if task.done() or len(pm.asked) > before:
                break
        note = None
        if not task.done():
            rid = pm.asked[-1][0]
            note = pm.grant_note(rid)
            pm.respond(rid, bool(answer))
        return await asyncio.wait_for(task, 2), note

    return asyncio.run(run())


def _preview(lo, hi, device="sample_x"):
    async def previewer(plan_name, params):
        return {"error": None, "truncated": False, "moves": [
            {"device": device, "target_range": [lo, hi], "violation_count": 0}]}
    return previewer


def test_covered_calls_need_no_card_and_count():
    pm = _pm()
    assert _ask(pm, MOVE, {"name": "sample_x", "position": 5}) == ((True, ""), None)
    assert _ask(pm, SET, {"name": "det_gain", "value": 2}) == ((True, ""), None)
    assert _ask(pm, "lightfall_move_motor", {"name": "sample_x", "position": 1}) == (
        (True, ""), None)
    assert pm.asked == []
    assert pm.active_grant.used == {("move", "sample_x"): 2, ("set", "det_gain"): 1}


def test_outside_the_envelope_raises_the_card_with_a_note():
    pm = _pm()
    (allowed, _), note = _ask(pm, MOVE, {"name": "sample_x", "position": 12}, answer=True)
    assert allowed and note == "sample_x target 12, approved up to 10"
    assert pm.active_grant.used == {}  # allowing it there does not use or widen the grant
    (allowed, _), note = _ask(pm, MOVE, {"name": "sample_x", "position": 12}, answer=False)
    assert not allowed and len(pm.asked) == 2


def test_counter_exhaustion_asks():
    pm = _pm()
    for _ in range(2):
        _ask(pm, MOVE, {"name": "sample_x", "position": 5})
    _, note = _ask(pm, MOVE, {"name": "sample_x", "position": 5}, answer=False)
    assert "all 2 approved moves are used" in note


def test_tools_the_grant_does_not_know_ask_without_a_note():
    pm = _pm()
    for tool in (tool_id("plan_tools", "lightfall_run_plan_code"),
                 tool_id("checkpoint_tools", "lightfall_restore_checkpoint"),
                 tool_id("other_server", "lightfall_move_motor"), "Bash"):
        _, note = _ask(pm, tool, {"name": "sample_x", "position": 5}, answer=False)
        assert note == "", tool
    assert len(pm.asked) == 4


def test_no_grant_means_todays_behaviour():
    pm = _pm(raw=None)
    _, note = _ask(pm, MOVE, {"name": "sample_x", "position": 5}, answer=False)
    assert note == "" and len(pm.asked) == 1


def test_plan_runs_are_checked_through_the_preview():
    pm = _pm()
    pm.plan_previewer = _preview(0, 9)
    assert _ask(pm, RUN, {"plan_name": "scan", "params": {}, "reason": "r"}) == (
        (True, ""), None)
    assert pm.asked == []
    _, note = _ask(pm, RUN, {"plan_name": "scan"}, answer=False)
    assert "all 1 approved runs are used" in note


def test_plan_outside_previewer_errors_and_timeouts_ask():
    pm = _pm()
    pm.plan_previewer = _preview(0, 11)
    _, note = _ask(pm, RUN, {"plan_name": "scan"}, answer=False)
    assert "approved 0 to 10" in note

    async def boom(plan_name, params):
        raise RuntimeError("no such device")

    pm.plan_previewer = boom
    _, note = _ask(pm, RUN, {"plan_name": "scan"}, answer=False)
    assert "could not be previewed: no such device" in note

    async def slow(plan_name, params):
        await asyncio.sleep(5)

    pm.plan_previewer = slow
    pm.PLAN_PREVIEW_TIMEOUT_S = 0.05
    _, note = _ask(pm, RUN, {"plan_name": "scan"}, answer=False)
    assert "took too long" in note
    assert pm.active_grant.used == {}

    called = []

    async def spy(plan_name, params):
        called.append(plan_name)

    pm.plan_previewer = spy
    _, note = _ask(pm, RUN, {"plan_name": "count"}, answer=False)
    assert "not in the approved work" in note and called == []  # no preview for an unlisted plan


def test_a_broken_check_falls_back_to_the_card(monkeypatch):
    pm = _pm()
    monkeypatch.setattr(pm._grant, "check_move", lambda *a, **k: 1 / 0)
    (allowed, _), note = _ask(pm, MOVE, {"name": "sample_x", "position": 5}, answer=False)
    assert not allowed and "could not be completed" in note and len(pm.asked) == 1


def test_non_dict_input_is_not_covered():
    pm = _pm()
    _, note = _ask(pm, MOVE, "sample_x 5", answer=False)
    assert "not in the approved work" in note


def test_always_allow_still_short_circuits():
    pm = _pm()
    pm.add_always_allowed(MOVE)
    assert _ask(pm, MOVE, {"name": "sample_x", "position": 99}) == ((True, ""), None)
    assert pm.active_grant.used == {}


def test_endings():
    pm = _pm()
    grant = pm._grant
    assert pm.end_grant("revoked") is True and pm.end_grant("again") is False
    assert pm.active_grant is None and grant.ended == "revoked" and pm._grant is None
    _, note = _ask(pm, MOVE, {"name": "sample_x", "position": 5}, answer=False)
    assert note == "" and len(pm.asked) == 1  # an ended grant is simply gone

    pm = _pm()
    grant = pm._grant
    pm.request_stop_after_step()
    assert grant.ended == "Stop after this step was pressed"
    assert _ask(pm, MOVE, {"name": "sample_x", "position": 5}) == (
        (False, STOP_AFTER_STEP_MESSAGE), None)

    pm = _pm()
    grant = pm._grant
    pm.cancel_all_pending()
    assert grant.ended == "the turn was cancelled"

    pm = _pm()  # ran out of time unnoticed: still announced once, then gone
    grant = pm._grant
    grant.started -= 601
    assert pm.active_grant is None and grant.ended == "its time limit passed"
    assert pm.end_grant("the turn finished") is True and pm.changes[-1] is grant
    assert grant.ended == "its time limit passed" and pm.end_grant("x") is False

    pm = _pm()
    old = pm._grant
    pm.set_grant(Grant(Envelope.from_dict(RAW)))
    assert old.ended == "replaced by a newer approval" and pm.active_grant is not old


def test_expiry_is_noticed_at_check_time():
    pm = _pm()
    pm._grant.started -= 601
    _, note = _ask(pm, MOVE, {"name": "sample_x", "position": 5}, answer=False)
    assert "time limit" in note and pm.active_grant is None and pm._grant is None
    assert pm.changes[-1].ended == "its time limit passed"


def test_grant_changed_fires_on_set_use_and_end():
    pm = _pm()
    grant = pm._grant
    _ask(pm, MOVE, {"name": "sample_x", "position": 5})
    pm.end_grant("revoked")
    assert len(pm.changes) == 3 and all(c is grant for c in pm.changes)


def test_work_approval_round_trip_and_cancel():
    pm = _pm(raw=None)
    seen = []
    pm.work_approval_requested.connect(lambda rid, view: seen.append((rid, view)))

    async def run(answer):
        task = asyncio.ensure_future(pm.request_work_approval({"title": "t"}))
        await asyncio.sleep(0.05)
        rid = seen[-1][0]
        assert pm.has_pending_work_approval(rid)
        answer(rid)
        return await asyncio.wait_for(task, 2)

    assert asyncio.run(run(lambda rid: pm.respond_to_work_approval(rid, True))) == (True, "")
    assert asyncio.run(run(lambda rid: pm.respond_to_work_approval(
        rid, False, "too wide"))) == (False, "too wide")
    assert asyncio.run(run(lambda rid: pm.cancel_all_pending())) == (
        False, "Cancelled by the user")
    assert seen[0][1] == {"title": "t"}


def test_unanswered_work_approval_expires_its_card():
    pm = _pm(raw=None)
    pm.WORK_APPROVAL_TIMEOUT_S = 0.05
    seen, expired = [], []
    pm.work_approval_requested.connect(lambda rid, view: seen.append(rid))
    pm.permission_expired.connect(expired.append)
    assert asyncio.run(pm.request_work_approval({})) == (
        False, "The user did not answer in time")
    assert expired == seen and len(seen) == 1


# --- a failed step ends the grant ----------------------------------------------

def _result(body, is_error=False):
    import json

    return {"content": [{"type": "text", "text": json.dumps(body)}], "is_error": is_error}


def test_tool_result_failed():
    from lightfall.claude.permission_manager import tool_result_failed

    assert tool_result_failed(_result({"success": False, "error": "limit"}))
    assert tool_result_failed({"content": "anything", "is_error": True})
    assert tool_result_failed({"content": '{"success": false}', "is_error": None})
    assert not tool_result_failed(_result({"success": True}))
    assert not tool_result_failed({"content": "moved", "is_error": False})
    assert not tool_result_failed(_result([1, 2])) and not tool_result_failed(None)


def test_failed_step_ends_the_grant():
    pm = _pm()
    grant = pm._grant
    args = {"name": "sample_x", "position": 5}
    _ask(pm, MOVE, args)
    pm.note_tool_call("t1", MOVE, args)
    pm.note_tool_result("t1", _result({"success": True}))
    assert pm.active_grant is grant
    pm.note_tool_call("t2", MOVE, args)
    pm.note_tool_result("t2", _result({"success": False, "error": "stalled"}))
    assert pm.active_grant is None and grant.ended == "lightfall_move_motor failed"


def test_other_tools_and_unknown_results_do_not_end_it():
    pm = _pm()
    pm.note_tool_call("t1", "Bash", {"command": "false"})
    pm.note_tool_result("t1", {"content": "exit 1", "is_error": True})
    pm.note_tool_result("never-seen", {"content": "x", "is_error": True})
    pm.note_tool_call("", MOVE, {})
    pm.note_tool_result("", {"content": "x", "is_error": True})
    assert pm.active_grant is not None


def test_a_refused_call_is_not_a_failed_step():
    pm = _pm()
    args = {"name": "sample_x", "position": 12}
    _ask(pm, MOVE, args, answer=False)  # outside the envelope, user says no
    pm.note_tool_call("t1", MOVE, args)
    pm.note_tool_result("t1", {"content": "User denied permission", "is_error": True})
    assert pm.active_grant is not None
    pm.note_tool_call("t2", MOVE, args)  # the same call allowed later, and failing
    pm.note_tool_result("t2", {"content": "boom", "is_error": True})
    assert pm.active_grant is None


def test_engine_abort_or_failure_ends_the_grant(monkeypatch):
    from PySide6.QtCore import QObject, Signal

    import lightfall.acquire.engine as engine_mod

    class Engine(QObject):
        sigAbort = Signal()
        sigException = Signal(Exception)

    engine = Engine()
    monkeypatch.setattr(engine_mod, "peek_engine", lambda: engine)
    pm = _pm()
    grant = pm._grant
    engine.sigAbort.emit()
    assert grant.ended == "a run was aborted"
    pm.set_grant(Grant(Envelope.from_dict(RAW)))
    grant = pm._grant
    engine.sigException.emit(RuntimeError("x"))
    assert grant.ended == "a run failed" and pm._watched_engine is engine


def test_stop_after_step_declines_a_waiting_proposal():
    pm = _pm(raw=None)

    async def run():
        task = asyncio.ensure_future(pm.request_work_approval({"title": "t"}))
        await asyncio.sleep(0.05)
        pm.request_stop_after_step()
        return await asyncio.wait_for(task, 2)

    assert asyncio.run(run()) == (False, STOP_AFTER_STEP_MESSAGE)
