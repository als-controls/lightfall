"""MCP tools for Qt widget interaction."""

from .controller import create_controller_tool
from .diagnostics import create_diagnostics_tools
from .logs import create_logs_tool
from .screenshot import create_screenshot_tool

#: Tool names on the ``qt`` server when only the agent UI surface is kept.
SURFACE_TOOL_NAMES = ("screenshot", "ui_snapshot", "ui_act", "ui_wait")


def create_qt_tools_server(target_window, surface_only: bool = False):
    """
    Create the ``qt`` ToolServer with all Qt tools bound to ``target_window``.

    Args:
        target_window: The QWidget to interact with
        surface_only: Only the agent UI surface (ui_snapshot/ui_act/ui_wait) and
            screenshot; no controller, logs or diagnostics tools.

    Returns:
        ToolServer with Qt tools
    """
    from lightfall.agents.tooling import ToolServer, as_tool_spec
    from lightfall.ui.surface.tools import create_surface_tools

    tools = [
        create_screenshot_tool(target_window),
        *create_surface_tools(target_window),
    ]
    if not surface_only:
        tools += [
            create_controller_tool(target_window),
            create_logs_tool(),
            *create_diagnostics_tools(target_window),
        ]
    return ToolServer(
        name="qt-tools",
        version="0.1.0",
        tools=tuple(as_tool_spec(t) for t in tools),
    )


__all__ = ["SURFACE_TOOL_NAMES", "create_qt_tools_server"]
