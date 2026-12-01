"""Sessions keep only the always-on tool servers their spec asks for, plus session-only
servers from the caller (story agents)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from lightfall.agents.spec import parse_agent_file
from lightfall.agents.tooling import ToolServer, tool, tool_id

SPEC = """---
name: {name}
description: test agent
tools: []
skills: []
memory: false
lightfall:
  subagent: false
{builtin}
---
You are a test agent.
"""


def _spec(tmp_path, name, builtin_line):
    p = tmp_path / f"{name}.md"
    p.write_text(SPEC.format(name=name, builtin=builtin_line), encoding="utf-8")
    return parse_agent_file(p, scope="core")


@pytest.fixture
def make_agent(qtbot, monkeypatch):
    monkeypatch.setattr("lightfall.claude.agent.ClaudeSDKClient", MagicMock())
    from PySide6.QtWidgets import QWidget

    from lightfall.claude.agent import QtClaudeAgent

    made = []

    def make(spec, **kw):
        target = QWidget()
        qtbot.addWidget(target)
        agent = QtClaudeAgent(target_window=target, require_approval=False, spec=spec,
                              backend="claude-code", **kw)
        made.append(agent)
        return agent

    yield make
    for a in made:
        a.stop()


def _qt_tools(agent):
    return sorted(t for t in agent.options.allowed_tools if t.startswith("mcp__qt__"))


def test_ui_only_keeps_exactly_the_surface(tmp_path, make_agent):
    agent = make_agent(_spec(tmp_path, "actor", "  builtin_tools: [ui]"))
    assert _qt_tools(agent) == sorted(tool_id("qt", n) for n in
                                      ("screenshot", "ui_snapshot", "ui_act", "ui_wait"))
    servers = set(agent.options.mcp_servers)
    assert "qt" in servers and not servers & {"bus", "skills", "content", "github"}


def test_empty_builtin_tools_keeps_none(tmp_path, make_agent):
    agent = make_agent(_spec(tmp_path, "verifier", "  builtin_tools: []"))
    assert not set(agent.options.mcp_servers) & {"qt", "bus", "skills", "content", "github"}


def test_absent_builtin_tools_keeps_everything(tmp_path, make_agent):
    agent = make_agent(_spec(tmp_path, "plain", ""))
    servers = set(agent.options.mcp_servers)
    assert {"qt", "bus", "skills", "content", "github"} <= servers
    assert tool_id("qt", "get_recent_logs") in agent.options.allowed_tools


def test_extra_server_is_added_and_auto_approved_for_this_session_only(tmp_path, make_agent):
    @tool(name="trace_query", description="read the trace", input_schema={})
    async def trace_query(args):
        return {"content": [{"type": "text", "text": "[]"}]}

    server = ToolServer("story", "0.1", (trace_query,))
    verifier = make_agent(_spec(tmp_path, "verifier", "  builtin_tools: []"),
                          extra_tool_servers=[("story", server, ["trace_query"])])
    other = make_agent(_spec(tmp_path, "other", "  builtin_tools: []"))
    tid = tool_id("story", "trace_query")
    assert "story" in verifier.options.mcp_servers
    assert tid in verifier.options.allowed_tools
    assert verifier._permission_manager.is_auto_approved(tid)
    assert not other._permission_manager.is_auto_approved(tid)


def test_builtin_story_actor_gets_only_the_surface(make_agent):
    from lightfall.agents import builtin_agents_dir

    actor = parse_agent_file(builtin_agents_dir() / "story-actor.md", scope="core")
    agent = make_agent(actor)
    assert sorted(agent.options.allowed_tools) == sorted(
        tool_id("qt", n) for n in ("screenshot", "ui_snapshot", "ui_act", "ui_wait"))


def test_exact_tool_sessions_get_no_cli_builtin_tools(tmp_path, make_agent):
    exact = make_agent(_spec(tmp_path, "actor", "  builtin_tools: [ui]"))
    plain = make_agent(_spec(tmp_path, "plain", ""))
    assert exact.options.tools == []          # no Bash/Read/Edit for story agents
    assert plain.options.tools is None        # the main assistant keeps the defaults
