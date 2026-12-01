from pathlib import Path

import pytest

from lightfall.agents.spec import AgentSpecError, parse_agent_file, resolve_template

GOOD = """---
name: saxs-specialist
description: SAXS data-quality specialist
model: sonnet
effort: medium
tools: [scan_planning, alignment]
skills: [saxs-conventions]
memory: false
lightfall:
  subagent: false
  on_message: auto
  forward_min_severity: warn
---
You are the SAXS specialist for {{beamline}}.
"""


def _write(tmp_path: Path, text: str, name: str = "a.md") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_parse_full_frontmatter(tmp_path):
    spec = parse_agent_file(_write(tmp_path, GOOD), scope="user")
    assert spec.name == "saxs-specialist"
    assert spec.description == "SAXS data-quality specialist"
    assert spec.model == "sonnet"
    assert spec.effort == "medium"
    assert spec.tools == ("scan_planning", "alignment")
    assert spec.skills == ("saxs-conventions",)
    assert spec.memory is False
    assert spec.subagent is False
    assert spec.on_message == "auto"
    assert spec.forward_min_severity == "warn"
    assert spec.scope == "user"
    assert spec.prompt.startswith("You are the SAXS specialist")


def test_parse_minimal_defaults(tmp_path):
    text = "---\nname: mini\ndescription: d\n---\nbody"
    spec = parse_agent_file(_write(tmp_path, text), scope="core")
    assert spec.tools == ()
    assert spec.memory is True
    assert spec.subagent is True
    assert spec.on_message == "queue"
    assert spec.forward_min_severity is None


@pytest.mark.parametrize("text", [
    "no frontmatter at all",
    "---\ndescription: missing name\n---\nbody",
    "---\nname: x\n---\nbody",                      # missing description
    "---\nname: x\ndescription: d\n---\n",          # empty body
    "---\nname: x\ndescription: d\nlightfall:\n  on_message: shout\n---\nb",  # bad enum
])
def test_parse_rejects(tmp_path, text):
    with pytest.raises(AgentSpecError):
        parse_agent_file(_write(tmp_path, text), scope="user")


def test_unknown_top_level_key_warns_not_raises(tmp_path):
    text = "---\nname: x\ndescription: d\nfuture_key: 1\n---\nbody"
    spec = parse_agent_file(_write(tmp_path, text), scope="user")  # must not raise
    assert spec.name == "x"


def test_resolve_template():
    assert resolve_template("hi {{beamline}}", {"beamline": "7.0.1"}) == "hi 7.0.1"


def test_resolve_template_unknown_var_raises():
    with pytest.raises(AgentSpecError):
        resolve_template("hi {{nope}}", {"beamline": "7.0.1"})


def test_parse_agent_file_rejects_unknown_template_var(tmp_path):
    text = "---\nname: x\ndescription: d\n---\nHello {{nope}}"
    with pytest.raises(AgentSpecError):
        parse_agent_file(_write(tmp_path, text), scope="user")


def test_parse_agent_file_accepts_known_template_var(tmp_path):
    text = "---\nname: x\ndescription: d\n---\nHello {{beamline}}"
    spec = parse_agent_file(_write(tmp_path, text), scope="user")
    assert spec.prompt == "Hello {{beamline}}"


def test_openable_defaults_true(tmp_path):
    text = "---\nname: x\ndescription: d\n---\nbody"
    spec = parse_agent_file(_write(tmp_path, text), scope="user")
    assert spec.openable is True


def test_openable_parsed_false_from_lightfall_block(tmp_path):
    text = "---\nname: x\ndescription: d\nlightfall:\n  openable: false\n---\nbody"
    spec = parse_agent_file(_write(tmp_path, text), scope="user")
    assert spec.openable is False


DEFAULTS = """---
name: story-actor
description: Plays a user
backend: agy
model: gemini-4-argon-high
max_turns: 40
lightfall:
  builtin_tools: [ui]
---
You are a user.
"""


def test_parse_session_defaults_and_builtin_tools(tmp_path):
    spec = parse_agent_file(_write(tmp_path, DEFAULTS), scope="core")
    assert spec.backend == "agy"
    assert spec.max_turns == 40
    assert spec.builtin_tools == ("ui",)


def test_session_defaults_absent_by_default(tmp_path):
    spec = parse_agent_file(_write(tmp_path, GOOD), scope="user")
    assert spec.backend is None and spec.max_turns is None
    assert spec.builtin_tools is None  # None = keep every always-on tool server


def test_empty_builtin_tools_is_kept_distinct_from_absent(tmp_path):
    text = DEFAULTS.replace("builtin_tools: [ui]", "builtin_tools: []")
    assert parse_agent_file(_write(tmp_path, text), scope="core").builtin_tools == ()


@pytest.mark.parametrize("bad", [
    DEFAULTS.replace("backend: agy", "backend: openai"),
    DEFAULTS.replace("builtin_tools: [ui]", "builtin_tools: [ui, shell]"),
    DEFAULTS.replace("max_turns: 40", "max_turns: -1"),
])
def test_invalid_session_defaults_rejected(tmp_path, bad):
    with pytest.raises(AgentSpecError):
        parse_agent_file(_write(tmp_path, bad), scope="core")
