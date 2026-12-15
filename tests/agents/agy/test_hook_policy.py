from __future__ import annotations

import pytest

from lightfall.agents.backends.agy.ask_tool import ASK_TOOL_ID
from lightfall.agents.backends.agy.hook_policy import decide


class FakePM:
    def __init__(self, auto=False, result=(True, ""), exc=None):
        self.auto = auto
        self.result = result
        self.exc = exc
        self.calls = []

    def is_auto_approved(self, tool):
        return self.auto

    async def request_permission(self, tool, tool_input):
        self.calls.append((tool, tool_input))
        if self.exc:
            raise self.exc
        return self.result


def _mcp(server, tool, args=None):
    return {"toolCall": {"name": "call_mcp_tool",
                         "args": {"ServerName": server, "ToolName": tool, "Arguments": args or {}}}}


async def _decide(payload, pm=None, *, require_approval=True):
    return await decide(payload, permission_manager=pm or FakePM(), require_approval=require_approval,
                        server_keys={"qt", "ask", "ext"})


async def test_lightfall_mcp_tool_asks_pm_with_tool_id():
    pm = FakePM()
    r = await _decide(_mcp("lightfall_qt", "click_widget", {"w": 1}), pm)
    assert r["decision"] == "allow"
    assert pm.calls == [("mcp__qt__click_widget", {"w": 1})]


async def test_external_server_uses_its_own_name():
    pm = FakePM()
    await _decide(_mcp("lightfall_ext", "do"), pm)
    assert pm.calls == [("mcp__ext__do", {})]


async def test_auto_approved_skips_pm():
    pm = FakePM(auto=True)
    assert (await _decide(_mcp("lightfall_qt", "x"), pm))["decision"] == "allow"
    assert pm.calls == []


async def test_require_approval_false_allows():
    pm = FakePM(result=(False, "no"))
    assert (await _decide(_mcp("lightfall_qt", "x"), pm, require_approval=False))["decision"] == "allow"
    assert pm.calls == []


async def test_ask_user_always_allowed():
    pm = FakePM(result=(False, "no"))
    assert ASK_TOOL_ID == "mcp__ask__ask_user"
    r = await _decide(_mcp("lightfall_ask", "ask_user"), pm)
    assert r["decision"] == "allow"
    assert pm.calls == []


async def test_pm_denial_reason_passed():
    r = await _decide(_mcp("lightfall_qt", "x"), FakePM(result=(False, "Nope")))
    assert r == {"decision": "deny", "reason": "Nope"}
    r = await _decide(_mcp("lightfall_qt", "x"), FakePM(result=(False, "")))
    assert r["reason"] == "User denied permission"


async def test_pm_exception_denies():
    r = await _decide(_mcp("lightfall_qt", "x"), FakePM(exc=RuntimeError("boom")))
    assert r == {"decision": "deny", "reason": "Permission system error: boom"}


async def test_unknown_server_denied():
    assert (await _decide(_mcp("evil", "x")))["decision"] == "deny"
    assert (await _decide(_mcp("lightfall_nope", "x")))["decision"] == "deny"
    p = {"toolCall": {"name": "list_resources", "args": {"ServerName": "evil"}}}
    assert (await _decide(p))["decision"] == "deny"


async def test_resource_probes_allowed_on_our_servers():
    for n in ("list_resources", "read_resource"):
        p = {"toolCall": {"name": n, "args": {"ServerName": "lightfall_qt"}}}
        assert (await _decide(p))["decision"] == "allow"


@pytest.mark.parametrize("name,perm", [
    ("view_file", "Read"), ("list_dir", "LS"), ("grep_search", "Grep"), ("find_by_name", "Glob"),
    ("write_to_file", "Write"), ("replace_file_content", "Edit"),
    ("multi_replace_file_content", "MultiEdit"), ("edit_file", "Edit"),
    ("read_file", "Read"), ("write_file", "Write"),
    ("run_command", "Bash"), ("read_url_content", "WebFetch"), ("search_web", "WebSearch"),
])
async def test_builtin_tools_go_through_pm_under_claude_names(name, perm):
    pm = FakePM()
    args = {"CommandLine": "dir"}
    r = await _decide({"toolCall": {"name": name, "args": args}}, pm)
    assert r["decision"] == "allow"
    assert pm.calls == [(perm, args)]


async def test_builtin_auto_approved_skips_pm():
    pm = FakePM(auto=True)
    r = await _decide({"toolCall": {"name": "view_file", "args": {"AbsolutePath": "C:/x"}}}, pm)
    assert r["decision"] == "allow" and pm.calls == []


async def test_builtin_denied_by_user():
    pm = FakePM(result=(False, "No shell"))
    r = await _decide({"toolCall": {"name": "run_command", "args": {}}}, pm)
    assert r == {"decision": "deny", "reason": "No shell"}


async def test_builtin_without_approval_allowed():
    r = await _decide({"toolCall": {"name": "run_command", "args": {}}}, require_approval=False)
    assert r["decision"] == "allow"


@pytest.mark.parametrize("name", ["browser_click", "execute_command", "schedule"])
async def test_unoffered_builtin_tools_denied(name):
    r = await _decide({"toolCall": {"name": name, "args": {}}})
    assert r == {"decision": "deny", "reason": f"Tool {name} is not available in Lightfall."}


async def test_malformed_payload_denied():
    assert (await _decide({}))["decision"] == "deny"


async def test_empty_and_unlisted_server_keys_denied():
    assert (await _decide(_mcp("lightfall_", "x")))["decision"] == "deny"
    pm = FakePM()
    r = await decide(_mcp("lightfall_qt", "x"), permission_manager=pm, require_approval=False,
                     server_keys={"other"})
    assert r["decision"] == "deny"
    assert pm.calls == []


async def test_read_resource_on_foreign_server_denied():
    p = {"toolCall": {"name": "read_resource", "args": {"ServerName": "evil"}}}
    assert (await _decide(p))["decision"] == "deny"


# ---- invoke_subagent (agy's subagent tool, gated as Claude's Task) -----------


def _invoke(**extra):
    args = {"Subagents": [{"Model": "inherit", "Prompt": "echo it", "Role": "r",
                           "TypeName": "echoer"}],
            "toolAction": "Delegating", "toolSummary": "echoer"}
    args.update(extra)
    return {"toolCall": {"name": "invoke_subagent", "args": args}}


async def test_invoke_subagent_gated_as_task():
    pm = FakePM()
    r = await _decide(_invoke(), pm)
    assert r["decision"] == "allow"
    # Display-only meta args are stripped, like the other built-ins.
    assert pm.calls == [("Task", {"Subagents": [{"Model": "inherit", "Prompt": "echo it",
                                                 "Role": "r", "TypeName": "echoer"}]})]


async def test_invoke_subagent_auto_approved_skips_pm():
    pm = FakePM(auto=True)
    r = await _decide(_invoke(), pm)
    assert r["decision"] == "allow" and pm.calls == []


async def test_invoke_subagent_denied_by_user():
    pm = FakePM(result=(False, "No delegation"))
    assert await _decide(_invoke(), pm) == {"decision": "deny", "reason": "No delegation"}


async def test_invoke_subagent_without_approval_allowed():
    pm = FakePM(result=(False, "unused"))
    r = await _decide(_invoke(), pm, require_approval=False)
    assert r["decision"] == "allow" and pm.calls == []


def test_agy_builtin_tools_offer_invoke_subagent():
    from lightfall.agents.backends.agy.hook_policy import AGY_BUILTIN_TOOLS, BUILTIN_PERMISSION_IDS

    assert BUILTIN_PERMISSION_IDS["invoke_subagent"] == "Task"
    assert "invoke_subagent" in AGY_BUILTIN_TOOLS
    assert set(AGY_BUILTIN_TOOLS) == set(BUILTIN_PERMISSION_IDS) - {
        "edit_file", "read_file", "write_file"}


async def test_stop_after_step_refuses_everything():
    from lightfall.claude.permission_manager import STOP_AFTER_STEP_MESSAGE

    pm = FakePM(auto=True)
    pm.stop_after_step_requested = True
    for payload, approval in ((_mcp("lightfall_qt", "x"), True),
                              (_mcp("lightfall_qt", "x"), False),
                              (_mcp("lightfall_ask", "ask_user"), True)):
        r = await _decide(payload, pm, require_approval=approval)
        assert r == {"decision": "deny", "reason": STOP_AFTER_STEP_MESSAGE}
    assert pm.calls == []


def test_operator_agent_lists_no_alias_of_another_tool():
    """agy 1.5 refuses an agent listing both replace_file_content and edit_file."""
    from lightfall.agents.backends.agy import home
    from lightfall.agents.backends.agy.hook_policy import (
        AGY_BUILTIN_TOOLS,
        BUILTIN_PERMISSION_IDS,
    )

    assert "edit_file" not in AGY_BUILTIN_TOOLS and "replace_file_content" in AGY_BUILTIN_TOOLS
    assert BUILTIN_PERMISSION_IDS["edit_file"] == "Edit"  # still gated if agy reports it
    assert "edit_file" not in home._OPERATOR_FRONTMATTER


def test_agy_caps_how_long_a_card_waits_for_the_user():
    """agy drops a tool call after 3 minutes; a card must give up before that."""
    import asyncio

    from lightfall.agents.backend import SessionConfig
    from lightfall.agents.backends.agy.backend import HUMAN_WAIT_LIMIT_S, AgyCliBackend
    from lightfall.claude.permission_manager import PermissionManager

    pm = PermissionManager()
    assert pm.max_human_wait_s is None and pm._human_wait(300) == 300
    cfg = SessionConfig(cwd=".", system_prompt="", tool_servers=[], external_servers={},
                        allowed_tools=[], subagents=[], skills_dir=None)
    AgyCliBackend(cfg, pm, True, agy="agy", project="p", location="l")
    assert HUMAN_WAIT_LIMIT_S < 180 and pm._human_wait(300) == HUMAN_WAIT_LIMIT_S

    pm.max_human_wait_s = 0.05
    expired = []
    pm.permission_expired.connect(expired.append)
    assert asyncio.run(pm.request_work_approval({"title": "t"})) == (
        False, "The user did not answer in time")
    assert len(expired) == 1 and pm.active_grant is None
