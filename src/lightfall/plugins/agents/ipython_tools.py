"""IPython console MCP tools for Claude assistant.

Provides tools for executing Python code in the embedded IPython console:
- Execute arbitrary Python code with output capture
- Push variables to the kernel namespace
- Clear console output
- Reset the kernel
- Interrupt agent code that is blocking the main thread
"""

from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

from lightfall.plugins.agents._mcp_helpers import mcp_error, mcp_result
from lightfall.plugins.tool_plugin import ToolPlugin
from lightfall.utils.logging import logger
from lightfall.utils.main_thread_interrupt import AgentInterrupt

# Console code runs on the Qt main thread; the window is frozen while it runs.
_DEFAULT_TIMEOUT_S = 30.0
_MAX_TIMEOUT_S = 300.0


def _clamp_timeout(value: Any) -> float:
    """Timeout from tool args, clamped to (0, _MAX_TIMEOUT_S]."""
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_S
    if timeout <= 0:
        return _DEFAULT_TIMEOUT_S
    return min(timeout, _MAX_TIMEOUT_S)


def _interrupt_details(exc: BaseException) -> dict[str, Any]:
    """Where interrupted code was stuck, plus a clean-up reminder."""
    import traceback

    frames = traceback.extract_tb(exc.__traceback__)
    # Drop the IPython machinery frames above the user's cell.
    user = [f for f in frames if "IPython" not in f.filename] or frames
    return {
        "interrupted_at": "".join(traceback.format_list(user[-12:])),
        "note": (
            "The code was interrupted mid-call. Anything it was doing may be "
            "half-done (e.g. a device partly staged, a signal mid-move); check "
            "state and clean up before continuing."
        ),
    }


class IPythonToolsAgent(ToolPlugin):
    """MCP tools for interacting with the IPython console.

    This plugin provides tools that allow Claude to:
    - Execute Python code in the embedded IPython console
    - Push variables to the kernel namespace for user access
    - Manage the console state (clear, reset)

    The IPython console has access to `main_window` and `app` objects,
    making it useful for interactive scripting and exploration.

    Security Note:
        Code execution happens in the same process as the application.
        The user has authorized Claude to run code via the MCP tool system.
    """

    @property
    def name(self) -> str:
        """Plugin name."""
        return "ipython_tools"

    @property
    def description(self) -> str:
        """Human-readable description for settings UI."""
        return "Execute Python code in the IPython console"

    @property
    def category(self) -> str:
        """Plugin category for settings UI."""
        return "scripting"

    def _get_main_window(self):
        """Get the main window instance.

        Returns:
            The LFMainWindow instance or None if not available.
        """
        from lightfall.core.application import LFApplication

        app = LFApplication.get_instance()
        return app.main_window if app else None

    def _get_ipython_panel(self):
        """Get the IPython panel instance.

        Returns:
            The IPythonPanel instance or None if not available.
        """
        window = self._get_main_window()
        if window is None:
            return None
        return window.get_panel("lightfall.panels.ipython")

    def _ensure_kernel_ready(self) -> bool:
        """Ensure the IPython kernel is initialized.

        If the panel already exists, checks kernel readiness.
        If the panel doesn't exist, creates it via add_panel but then
        immediately hides it so the user's layout isn't disrupted.

        Returns:
            True if kernel is available, False otherwise.
        """
        panel = self._get_ipython_panel()
        if panel is not None:
            return panel._kernel_manager is not None

        # Panel doesn't exist yet — create it, then hide so it doesn't
        # pop up unexpectedly when Claude runs code.
        window = self._get_main_window()
        if window is None:
            return False

        panel = window.add_panel("lightfall.panels.ipython")
        if panel is None:
            return False

        # Hide the panel so it doesn't visually pop up.
        # The kernel stays alive in the background.
        dm = getattr(window, "_docking_manager", None)
        if dm is not None:
            dm.hide_panel("lightfall.panels.ipython")

        return panel._kernel_manager is not None

    def create_tools(self) -> list[Any]:
        """Create IPython MCP tools.

        Returns:
            List of tool functions.
        """
        from lightfall.agents.tooling import tool

        @tool(
            name="lightfall_ipython_execute",
            description=(
                "Execute Python code in the IPython console. "
                "The console has access to `main_window` and `app` objects. "
                "Returns the output (stdout/stderr) and any result value. "
                "Use this for interactive scripting, debugging, or exploring the application.\n\n"
                "The code runs on the Qt main thread: while it runs, the whole Lightfall "
                "window is frozen. Never call anything that can block without a time "
                "limit. Bound every wait (`status.wait(timeout=5)`, not `status.wait()`), "
                "and be aware that ophyd `stage()`/`unstage()`, `trigger()`, "
                "`set(...).wait()` and readback-polling loops wait with NO timeout. Run "
                "those on a background thread (`threading.Thread(target=dev.stage, "
                "daemon=True).start()`, then poll it) or through the RunEngine as a plan. "
                "No long `time.sleep`, and no nested Qt event loops (`dialog.exec()`).\n\n"
                "Code still running at `timeout` is interrupted with AgentInterrupt "
                "(like Ctrl-C). The result then has error_type 'AgentInterrupt' and the "
                "stack where it was stuck; whatever it was doing may be half-done (e.g. a "
                "device left partly staged), so check and clean up before going on."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": (
                            "Python code to execute. Can be multiple lines. "
                            "The code runs in the same namespace as the IPython console."
                        ),
                    },
                    "capture_output": {
                        "type": "boolean",
                        "description": (
                            "Whether to capture and return stdout/stderr. "
                            "Default is True. Set to False for code that produces "
                            "large output or interacts with Qt event loop."
                        ),
                        "default": True,
                    },
                    "timeout": {
                        "type": "number",
                        "description": (
                            "Seconds before still-running code is interrupted "
                            f"(default {_DEFAULT_TIMEOUT_S:.0f}, max {_MAX_TIMEOUT_S:.0f}). "
                            "The window is frozen for this long if the code blocks, "
                            "so raise it only for code that is known to be slow."
                        ),
                        "default": _DEFAULT_TIMEOUT_S,
                    },
                },
                "required": ["code"],
            },
        )
        async def execute_code(args: dict) -> dict[str, Any]:
            """Execute Python code in the IPython console."""
            from lightfall.auth.engine_guard import agent_denial
            from lightfall.claude._internal.threading import run_on_main_thread

            # Arbitrary code can drive devices and the engine directly.
            if denied := agent_denial("DEVICE_CONTROL"):
                return mcp_error(denied)

            code = args["code"]
            capture_output = args.get("capture_output", True)
            timeout = _clamp_timeout(args.get("timeout"))

            def _execute():
                # Ensure panel is open
                if not self._ensure_kernel_ready():
                    return mcp_result({
                        "success": False,
                        "error": "IPython console not available. Install with: pip install qtconsole ipykernel",
                    })

                panel = self._get_ipython_panel()
                if panel is None or panel._kernel_manager is None:
                    return mcp_result({
                        "success": False,
                        "error": "IPython kernel not initialized",
                    })

                kernel = panel._kernel_manager.kernel
                shell = kernel.shell

                # Execute with optional output capture
                stdout_capture = io.StringIO()
                stderr_capture = io.StringIO()

                try:
                    if capture_output:
                        with redirect_stdout(stdout_capture), redirect_stderr(stderr_capture):
                            result = shell.run_cell(code, store_history=True)
                    else:
                        result = shell.run_cell(code, store_history=True)

                    # Build response
                    response = {
                        "success": result.success,
                        "execution_count": result.execution_count,
                    }

                    if capture_output:
                        stdout_val = stdout_capture.getvalue()
                        stderr_val = stderr_capture.getvalue()
                        if stdout_val:
                            response["stdout"] = stdout_val
                        if stderr_val:
                            response["stderr"] = stderr_val

                    # Include result if there was one (not None)
                    if result.result is not None:
                        try:
                            response["result"] = repr(result.result)
                        except Exception:
                            response["result"] = "<unprintable result>"

                    # Include error info if execution failed
                    if not result.success and result.error_in_exec is not None:
                        response["error"] = str(result.error_in_exec)
                        response["error_type"] = type(result.error_in_exec).__name__
                        if isinstance(result.error_in_exec, AgentInterrupt):
                            response.update(_interrupt_details(result.error_in_exec))

                    return mcp_result(response)

                except Exception as e:
                    logger.error("Error executing code in IPython: {}", e)
                    return mcp_result({
                        "success": False,
                        "error": str(e),
                        "error_type": type(e).__name__,
                    })

            return run_on_main_thread(
                _execute,
                timeout=timeout,
                interrupt_on_timeout=True,
                label="lightfall_ipython_execute",
            )

        @tool(
            name="lightfall_ipython_push_variable",
            description=(
                "Push a variable to the IPython console namespace. "
                "The variable will be available for the user to use interactively. "
                "Useful for sharing data or objects you've created with the user."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Variable name (must be a valid Python identifier)",
                    },
                    "value_code": {
                        "type": "string",
                        "description": (
                            "Python expression that evaluates to the value to push. "
                            "This is evaluated in the kernel namespace."
                        ),
                    },
                },
                "required": ["name", "value_code"],
            },
        )
        async def push_variable(args: dict) -> dict[str, Any]:
            """Push a variable to the IPython namespace."""
            from lightfall.auth.engine_guard import agent_denial
            from lightfall.claude._internal.threading import run_on_main_thread

            if denied := agent_denial("DEVICE_CONTROL"):  # value_code is evaluated
                return mcp_error(denied)

            name = args["name"]
            value_code = args["value_code"]

            def _push():
                # Validate variable name
                if not name.isidentifier():
                    return mcp_result({
                        "success": False,
                        "error": f"'{name}' is not a valid Python identifier",
                    })

                # Ensure panel is open
                if not self._ensure_kernel_ready():
                    return mcp_result({
                        "success": False,
                        "error": "IPython console not available",
                    })

                panel = self._get_ipython_panel()
                if panel is None or panel._kernel_manager is None:
                    return mcp_result({
                        "success": False,
                        "error": "IPython kernel not initialized",
                    })

                kernel = panel._kernel_manager.kernel
                shell = kernel.shell

                try:
                    # Evaluate the value expression
                    value = shell.user_ns_hidden.get("__builtins__", {})
                    value = eval(value_code, shell.user_global_ns, shell.user_ns)

                    # Push to namespace
                    shell.push({name: value})

                    return mcp_result({
                        "success": True,
                        "variable": name,
                        "value_repr": repr(value)[:200],  # Truncate long reprs
                    })
                except Exception as e:
                    logger.error("Error pushing variable to IPython: {}", e)
                    return mcp_result({
                        "success": False,
                        "error": str(e),
                        "error_type": type(e).__name__,
                    })

            return run_on_main_thread(
                _push,
                timeout=_DEFAULT_TIMEOUT_S,
                interrupt_on_timeout=True,
                label="lightfall_ipython_push_variable",
            )

        @tool(
            name="lightfall_ipython_get_namespace",
            description=(
                "Get information about variables in the IPython namespace. "
                "Useful for understanding what's available to work with."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "filter_prefix": {
                        "type": "string",
                        "description": (
                            "Only include variables starting with this prefix. "
                            "Leave empty for all user variables."
                        ),
                        "default": "",
                    },
                    "include_private": {
                        "type": "boolean",
                        "description": "Include variables starting with underscore",
                        "default": False,
                    },
                },
            },
        )
        async def get_namespace(args: dict) -> dict[str, Any]:
            """Get IPython namespace information."""
            from lightfall.claude._internal.threading import run_on_main_thread

            filter_prefix = args.get("filter_prefix", "")
            include_private = args.get("include_private", False)

            def _get_ns():
                panel = self._get_ipython_panel()
                if panel is None or panel._kernel_manager is None:
                    return mcp_result({
                        "success": False,
                        "error": "IPython console not available or not initialized",
                    })

                kernel = panel._kernel_manager.kernel
                shell = kernel.shell

                # Get user namespace (excluding internal IPython stuff)
                user_ns = shell.user_ns
                internal_keys = set(shell.user_ns_hidden.keys())

                variables = {}
                for name, value in user_ns.items():
                    # Skip internal names
                    if name in internal_keys:
                        continue
                    # Skip private unless requested
                    if not include_private and name.startswith("_"):
                        continue
                    # Apply prefix filter
                    if filter_prefix and not name.startswith(filter_prefix):
                        continue

                    try:
                        type_name = type(value).__name__
                        value_repr = repr(value)[:100]  # Truncate
                    except Exception:
                        type_name = "<unknown>"
                        value_repr = "<unprintable>"

                    variables[name] = {
                        "type": type_name,
                        "repr": value_repr,
                    }

                return mcp_result({
                    "success": True,
                    "variables": variables,
                    "count": len(variables),
                })

            return run_on_main_thread(_get_ns)

        @tool(
            name="lightfall_ipython_clear",
            description="Clear the IPython console output display.",
            input_schema={
                "type": "object",
                "properties": {},
            },
        )
        async def clear_console(args: dict) -> dict[str, Any]:
            """Clear the IPython console."""
            from lightfall.claude._internal.threading import run_on_main_thread

            def _clear():
                panel = self._get_ipython_panel()
                if panel is None:
                    return mcp_result({
                        "success": False,
                        "error": "IPython console not available",
                    })

                panel.action_clear()
                return mcp_result({"success": True})

            return run_on_main_thread(_clear)

        @tool(
            name="lightfall_ipython_reset",
            description=(
                "Reset the IPython kernel, clearing all variables and state. "
                "The initial namespace (main_window, app) will be restored."
            ),
            input_schema={
                "type": "object",
                "properties": {},
            },
        )
        async def reset_kernel(args: dict) -> dict[str, Any]:
            """Reset the IPython kernel."""
            from lightfall.claude._internal.threading import run_on_main_thread

            def _reset():
                panel = self._get_ipython_panel()
                if panel is None:
                    return mcp_result({
                        "success": False,
                        "error": "IPython console not available",
                    })

                panel.action_reset_kernel()
                return mcp_result({
                    "success": True,
                    "message": "Kernel reset. Initial namespace restored.",
                })

            return run_on_main_thread(_reset)

        @tool(
            name="lightfall_interrupt_main_thread",
            description=(
                "Break code that is blocking Lightfall's Qt main thread (frozen "
                "window, or tools failing with 'Timeout waiting for main thread "
                "execution'). Raises AgentInterrupt in the main thread, like Ctrl-C, "
                "and returns the stack it was stuck in. Always allowed.\n\n"
                "By default it only interrupts agent console code "
                "(lightfall_ipython_execute / push_variable). With force=true it "
                "interrupts whatever Python code holds the main thread (the user's own "
                "console cell, a panel callback); only use force after reading the "
                "stack and telling the user what will be interrupted. Cannot break C "
                "code that holds the GIL."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "force": {
                        "type": "boolean",
                        "description": "Interrupt even if it is not agent code.",
                        "default": False,
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why; carried in the exception and the log.",
                    },
                },
            },
        )
        async def interrupt_main_thread(args: dict) -> dict[str, Any]:
            """Interrupt code blocking the main thread (runs off the main thread)."""
            import asyncio
            import threading

            from lightfall.utils import main_thread_interrupt as mti

            if threading.current_thread() is threading.main_thread():
                # A tool running on the main thread means the main thread is free.
                return mcp_result({"interrupted": False, "detail": "Main thread is not blocked."})

            force = bool(args.get("force", False))
            reason = args.get("reason") or "interrupted via lightfall_interrupt_main_thread"
            running = mti.armed_label()
            stack = mti.main_thread_stack()
            sent = mti.interrupt_main_thread(reason, only_if_armed=not force)
            if not sent:
                return mcp_result({
                    "interrupted": False,
                    "detail": "No agent console code is running; pass force=true to "
                              "interrupt whatever holds the main thread.",
                    "main_thread_stack": stack,
                })
            await asyncio.sleep(1.0)
            after = mti.main_thread_stack()
            return mcp_result({
                "interrupted": True,
                "target": running or "non-agent code (force)",
                "stack_before": stack,
                "stack_after_1s": after,
                "detail": "If stack_after_1s still shows the same blocking call, it is "
                          "stuck in C code and Lightfall needs a restart.",
            })

        return [
            execute_code,
            push_variable,
            get_namespace,
            clear_console,
            reset_kernel,
            interrupt_main_thread,
        ]
