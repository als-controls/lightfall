"""Verify the builtin manifest exposes 14 agent entries (no skill/mcp_tool entries)."""
from __future__ import annotations


def test_manifest_has_14_agent_entries_and_no_skill_or_mcp_tool_entries():
    from lightfall.plugins.builtin_manifest import builtin_manifest

    type_counts: dict[str, int] = {}
    for entry in builtin_manifest.plugins:
        type_counts.setdefault(entry.type_name, 0)
        type_counts[entry.type_name] += 1

    assert type_counts.get("tool") == 14
    assert type_counts.get("skill", 0) == 0
    assert type_counts.get("mcp_tool", 0) == 0


def test_manifest_lists_expected_agent_names():
    from lightfall.plugins.builtin_manifest import builtin_manifest

    agent_names = {e.name for e in builtin_manifest.plugins if e.type_name == "tool"}
    assert agent_names == {
        "alignment", "plan_design", "scan_planning", "panel_design", "panel_builder",
        "device_tools", "plan_tools", "engine_tools", "ipython_tools",
        "lightfall_core_tools", "autonomous_experiment", "current_esaf", "checkpoint_tools", "logbook_tools",
    }
    # skill_docs is GONE
    assert "skill_docs" not in agent_names


def test_manifest_agent_import_paths_resolve():
    """Each agent's import_path must be importable and yield an ToolPlugin subclass."""
    import importlib

    from lightfall.plugins.builtin_manifest import builtin_manifest
    from lightfall.plugins.tool_plugin import ToolPlugin

    for entry in builtin_manifest.plugins:
        if entry.type_name != "tool":
            continue
        module_path, class_name = entry.import_path.split(":")
        mod = importlib.import_module(module_path)
        cls = getattr(mod, class_name)
        assert issubclass(cls, ToolPlugin), f"{entry.import_path} is not an ToolPlugin"


def test_autonomous_experiment_registered():
    """Focused regression — ensures the new plugin entry can't silently drop."""
    from lightfall.plugins.builtin_manifest import builtin_manifest

    matching = [
        e for e in builtin_manifest.plugins
        if e.type_name == "tool" and e.name == "autonomous_experiment"
    ]
    assert len(matching) == 1, "exactly one autonomous_experiment agent entry expected"
    assert matching[0].import_path == (
        "lightfall.plugins.agents.autonomous_experiment:AutonomousExperimentAgent"
    )
