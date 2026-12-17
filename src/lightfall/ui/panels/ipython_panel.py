"""IPython console panel for interactive Python access.

Provides an embedded IPython console with:
- Direct access to live application objects
- Widget targeting feature to capture UI widgets into the namespace
- Access to main_window and app for scripting
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QAction, QCursor
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.panels.base import BasePanel, PanelMetadata
from lightfall.ui.toast import ToastManager
from lightfall.utils.logging import logger

if TYPE_CHECKING:
    from PySide6.QtGui import QKeyEvent


_PROVISIONAL_COMPLETER_PATCHED = False

#: Session id stamped on the messages of cells an agent runs. The console drops
#: them and shows a one-piece record instead: qtconsole (5.7) garbles
#: multi-line output inserted above the prompt and can push a traceback into
#: the user's input line, which then stops accepting input.
AGENT_SESSION = "lightfall-agent"
#: Longest code / output shown in an agent cell's record in the console.
_AGENT_RECORD_LINES = 8
_AGENT_RECORD_CHARS = 600

_CONSOLE_CLASS = None


def _console_class():
    """RichJupyterWidget that ignores the kernel output of agent cells."""
    global _CONSOLE_CLASS
    if _CONSOLE_CLASS is None:
        from qtconsole.rich_jupyter_widget import RichJupyterWidget

        class LightfallConsole(RichJupyterWidget):
            def _dispatch(self, msg):  # connected to every kernel channel
                if (msg.get("parent_header") or {}).get("session") == AGENT_SESSION:
                    return
                super()._dispatch(msg)

        _CONSOLE_CLASS = LightfallConsole
    return _CONSOLE_CLASS


def _clip(text: str) -> str:
    lines = text.rstrip("\n").splitlines()
    clipped = "\n".join(lines[:_AGENT_RECORD_LINES])
    if len(clipped) > _AGENT_RECORD_CHARS:
        clipped = clipped[:_AGENT_RECORD_CHARS]
    if clipped != text.rstrip("\n"):
        clipped += " …"
    return clipped


def agent_cell_html(code: str, count: int | None, result: Any = None,
                    stdout: str = "", error: BaseException | None = None) -> str:
    """The console's record of one agent cell, as a single HTML block."""
    import html

    def pre(text: str, color: str | None = None) -> str:
        style = "margin:0; white-space:pre-wrap;" + (f" color:{color};" if color else "")
        return f'<pre style="{style}">{html.escape(_clip(text))}</pre>'

    n = "" if count is None else f" [{count}]"
    parts = [f'<pre style="margin:0; color:#8a8a8a;">[agent] In{n}:</pre>',
             pre(code, "#8a8a8a")]
    if stdout:
        parts.append(pre(stdout))
    if error is not None:
        parts.append(pre(f"{type(error).__name__}: {error}", "#e06c75"))
    elif result is not None:
        try:
            text = repr(result)
        except Exception:
            text = "<unprintable result>"
        parts.append(pre(f"Out{n}: {text}"))
    return "".join(parts) + "<br>"


def _suppress_provisional_completer_warning() -> None:
    """Stop IPython's provisional-completer guardrail from crashing Tab completion.

    ``IPython.core.completer`` installs a process-wide
    ``warnings.filterwarnings("error", category=ProvisionalCompleterWarning)``
    filter at import time (completer.py:306). It is a guardrail meant to force
    *callers* of the unstable completion API to opt in via the
    ``provisionalcompleter()`` context manager.

    With our in-process kernel, Tab completion runs synchronously on the GUI
    thread, and ipykernel consumes the completion generator lazily -- *outside*
    that suppression context -- so the ``ProvisionalCompleterWarning`` leaks and
    is raised as an exception. Colliding with qtconsole's ``QSyntaxHighlighter``
    re-entrancy under PySide6, this escalates into a hard interpreter abort
    (``_PyThreadState_Attach: non-NULL old thread state``).

    As consumers of IPython (not authors of the provisional API) the guardrail
    does not apply to us, so we prepend an ``"ignore"`` filter for this category,
    which takes precedence over IPython's module-level ``"error"`` filter. The
    install is process-global and idempotent.
    """
    global _PROVISIONAL_COMPLETER_PATCHED
    if _PROVISIONAL_COMPLETER_PATCHED:
        return
    import warnings

    try:
        from IPython.core.completer import ProvisionalCompleterWarning
    except Exception as exc:  # pragma: no cover - IPython ships with qtconsole
        logger.debug("Could not suppress ProvisionalCompleterWarning: {}", exc)
        return

    warnings.filterwarnings("ignore", category=ProvisionalCompleterWarning)
    _PROVISIONAL_COMPLETER_PATCHED = True
    logger.debug("Suppressed IPython ProvisionalCompleterWarning escalation")


class WidgetTargetingFilter(QObject):
    """Event filter for capturing widget clicks during targeting mode.

    When active, this filter intercepts mouse clicks anywhere in the application
    and emits the clicked widget. Escape key cancels targeting mode.

    Signals:
        widget_captured: Emitted when a widget is clicked during targeting.
        targeting_cancelled: Emitted when targeting is cancelled (Escape).
    """

    widget_captured = Signal(QWidget)
    targeting_cancelled = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        """Initialize the targeting filter.

        Args:
            parent: Parent object.
        """
        super().__init__(parent)
        self._active = False
        self._original_cursor: QCursor | None = None

    @property
    def is_active(self) -> bool:
        """Whether targeting mode is currently active."""
        return self._active

    def activate(self) -> None:
        """Activate widget targeting mode.

        Installs the event filter on QApplication and sets crosshair cursor.
        """
        if self._active:
            return

        app = QApplication.instance()
        if app is None:
            logger.warning("Cannot activate targeting: no QApplication instance")
            return

        self._active = True
        app.installEventFilter(self)

        # Store original cursor and set crosshair
        self._original_cursor = QCursor(app.overrideCursor() or Qt.CursorShape.ArrowCursor)
        app.setOverrideCursor(QCursor(Qt.CursorShape.CrossCursor))

        logger.debug("Widget targeting mode activated")

    def deactivate(self) -> None:
        """Deactivate widget targeting mode.

        Removes the event filter and restores the original cursor.
        """
        if not self._active:
            return

        self._active = False

        app = QApplication.instance()
        if app:
            app.removeEventFilter(self)
            app.restoreOverrideCursor()

        logger.debug("Widget targeting mode deactivated")

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Filter events to capture widget clicks and escape key.

        Args:
            obj: Object receiving the event.
            event: The event.

        Returns:
            True if event was handled, False otherwise.
        """
        if not self._active:
            return False

        if event.type() == QEvent.Type.MouseButtonPress:
            # Capture the widget under the mouse
            if isinstance(obj, QWidget):
                self.widget_captured.emit(obj)
                self.deactivate()
                return True

        elif event.type() == QEvent.Type.KeyPress:
            key_event: QKeyEvent = event  # type: ignore[assignment]
            if key_event.key() == Qt.Key.Key_Escape:
                self.targeting_cancelled.emit()
                self.deactivate()
                return True

        return False


class IPythonPanel(BasePanel):
    """Interactive IPython console panel.

    Provides an embedded IPython console using QtConsole with:
    - Access to `main_window` and `app` objects in the namespace
    - Widget targeting feature to capture any UI widget
    - Kernel reset capability

    The console uses an in-process kernel for direct access to live
    application objects, allowing interactive exploration and scripting.

    Example:
        >>> # In the IPython console:
        >>> main_window.setWindowTitle("New Title")
        >>> app.services  # Access application services
        >>> # After capturing a widget:
        >>> widget_1.setStyleSheet("background: red")
    """

    panel_metadata: ClassVar[PanelMetadata] = PanelMetadata(
        id="lightfall.panels.ipython",
        name="IPython Console",
        description="Interactive Python console with access to application objects",
        icon="terminal",
        category="Developer",
        menu_order=10,
        singleton=True,
        closable=True,
        keywords=["ipython", "console", "python", "scripting", "repl", "terminal"],
        # qtconsole's import chain is ~0.7 s; warm it off the GUI thread.
        warmup_import="qtconsole.inprocess",
        # Docking preferences - tool panel, bottom area
        default_area="bottom",
        in_default_sidebar=False,  # not on the default bar; View > Panels adds it
        sidebar_group="top",
        auto_hide=True,
        sidebar_order=0,
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        """Initialize the IPython panel.

        Args:
            parent: Parent widget.
        """
        self._kernel_manager = None
        self._kernel_client = None
        self._jupyter_widget = None
        self._targeting_filter: WidgetTargetingFilter | None = None
        self._target_action: QAction | None = None
        self._widget_counter = 0
        self._qtconsole_available = False
        super().__init__(parent)

    def _setup_ui(self) -> None:
        """Set up the panel UI."""
        # Check if qtconsole is available
        try:
            from qtconsole.inprocess import QtInProcessKernelManager  # noqa: F401
            from qtconsole.rich_jupyter_widget import RichJupyterWidget  # noqa: F401

            self._qtconsole_available = True
        except ImportError:
            self._qtconsole_available = False
            self._setup_unavailable_ui()
            return

        # Create title bar controls
        self._create_title_bar_actions()

        # Create Jupyter widget
        self._setup_jupyter_widget()

    def _setup_unavailable_ui(self) -> None:
        """Set up UI when qtconsole is not available."""
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(20, 20, 20, 20)

        label = QLabel(
            "IPython console is not available.\n\n"
            "To enable it, install the optional dependencies:\n\n"
            "    pip install lightfall[ipython]\n\n"
            "Or install directly:\n\n"
            "    pip install qtconsole ipykernel"
        )
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(label)

        self._layout.addWidget(container)
        logger.warning("qtconsole not available - IPython panel disabled")

    def _create_title_bar_actions(self) -> None:
        """Create the panel's title bar controls.

        Adds the Target Widget, Clear, and Reset Kernel buttons to the
        PanelTitleBar. Target Widget is a checkable toggle that activates
        click-to-capture targeting mode.
        """
        # Target Widget action (checkable toggle for click-to-capture mode)
        self._target_action = self.add_title_bar_button(
            "mdi6.target",
            "Target Widget",
            self._on_target_triggered,
            checkable=True,
        )

        # Clear action
        self.add_title_bar_button("mdi6.trash-can", "Clear", self._on_clear)

        # Reset Kernel action
        self.add_title_bar_button("mdi6.restart", "Reset Kernel", self._on_reset_kernel)

    def _setup_jupyter_widget(self) -> None:
        """Set up the Jupyter/IPython widget with in-process kernel."""
        from qtconsole.inprocess import QtInProcessKernelManager

        # Create kernel manager and start kernel
        self._kernel_manager = QtInProcessKernelManager()
        self._kernel_manager.start_kernel()

        # Neutralize IPython's provisional-completer guardrail before any Tab
        # completion can run on the GUI thread (otherwise it can hard-crash).
        _suppress_provisional_completer_warning()

        # Get kernel and set up namespace
        kernel = self._kernel_manager.kernel
        self._setup_initial_namespace(kernel)

        # Create client
        self._kernel_client = self._kernel_manager.client()
        self._kernel_client.start_channels()

        # Create the Jupyter widget
        self._jupyter_widget = _console_class()()
        self._jupyter_widget.kernel_manager = self._kernel_manager
        self._jupyter_widget.kernel_client = self._kernel_client

        # Apply console style based on current theme
        self._apply_console_style()

        self._layout.addWidget(self._jupyter_widget)

        # Set up widget targeting filter
        self._targeting_filter = WidgetTargetingFilter(self)
        self._targeting_filter.widget_captured.connect(self._on_widget_captured)
        self._targeting_filter.targeting_cancelled.connect(self._on_targeting_cancelled)

        logger.info("IPython console initialized")

    def ensure_kernel(self) -> bool:
        """Ensure the in-process IPython kernel exists.

        Initializes the kernel (and Jupyter widget) if it has not been
        created yet. Returns True if a kernel is available afterwards.
        """
        if self._kernel_manager is not None:
            return True
        if not self._qtconsole_available:
            return False
        self._setup_jupyter_widget()
        return self._kernel_manager is not None

    @property
    def shell(self):
        """The live IPython InteractiveShell, or None if no kernel."""
        if self._kernel_manager is None:
            return None
        return self._kernel_manager.kernel.shell

    def _apply_console_style(self) -> None:
        """Apply syntax style to the Jupyter widget based on the current theme.

        Uses the PreferencesManager for the console style preference,
        defaulting to monokai for dark themes and default for light.
        """
        if self._jupyter_widget is None:
            return

        from qtconsole.styles import sheet_from_template

        try:
            from lightfall.ui.preferences import PreferencesManager
            prefs = PreferencesManager.get_instance()
            syntax_style = prefs.get("console_syntax_style", "")
        except Exception:
            syntax_style = ""

        # Auto-detect from theme if not explicitly set
        if not syntax_style:
            try:
                from lightfall.ui.theme import ThemeManager
                is_dark = ThemeManager.get_instance().is_dark
            except Exception:
                is_dark = True
            syntax_style = "dracula" if is_dark else "default"

        # Apply the Pygments syntax style
        self._jupyter_widget.syntax_style = syntax_style

        # Generate matching stylesheet from qtconsole's template
        dark_styles = {
            "monokai", "native", "vim", "fruity", "rrt", "dracula",
            "one-dark", "nord", "nord-darker", "gruvbox-dark",
            "paraiso-dark", "solarized-dark", "github-dark",
            "inkpot", "stata-dark",
        }
        colors = "linux" if syntax_style in dark_styles else "lightbg"
        base_sheet = sheet_from_template(syntax_style, colors=colors)

        self._jupyter_widget.style_sheet = base_sheet

        logger.debug("Applied console syntax style: {}", syntax_style)

    def _setup_initial_namespace(self, kernel: Any) -> None:
        """Set up the initial kernel namespace with application objects.

        Args:
            kernel: The IPython kernel.
        """
        from lightfall.core.application import LFApplication

        app = LFApplication.get_instance()

        # Add main_window and app to namespace
        kernel.shell.push({
            "main_window": app.main_window,
            "app": app,
        })

        logger.debug("Initial namespace set up with main_window and app")

    def _on_target_triggered(self, checked: bool) -> None:
        """Handle target widget action toggled.

        Args:
            checked: Whether the action is checked.
        """
        if self._targeting_filter is None:
            return

        if checked:
            self._targeting_filter.activate()
        else:
            self._targeting_filter.deactivate()

    def _on_widget_captured(self, widget: QWidget) -> None:
        """Handle widget capture.

        Args:
            widget: The captured widget.
        """
        # Generate variable name
        var_name = self._generate_variable_name(widget)

        # Push to kernel namespace
        self.push_variable(var_name, widget)

        # Update UI
        if self._target_action:
            self._target_action.setChecked(False)

        # Show toast notification
        widget_class = widget.__class__.__name__
        object_name = widget.objectName() or "(no name)"
        ToastManager.get_instance().success(
            "Widget captured",
            f"{var_name} = {widget_class} ({object_name})",
        )

        logger.info("Captured widget: {} -> {}", widget_class, var_name)

    def _on_targeting_cancelled(self) -> None:
        """Handle targeting mode cancelled."""
        if self._target_action:
            self._target_action.setChecked(False)

        ToastManager.get_instance().info("Widget targeting cancelled")

    def _generate_variable_name(self, widget: QWidget) -> str:
        """Generate a variable name for a captured widget.

        Uses the widget's objectName if available, otherwise generates
        a sequential name like widget_1, widget_2, etc.

        Args:
            widget: The widget to name.

        Returns:
            A valid Python variable name.
        """
        object_name = widget.objectName()

        if object_name:
            # Clean up object name to be a valid Python identifier
            # Replace dots and dashes with underscores
            clean_name = object_name.replace(".", "_").replace("-", "_")
            # Remove leading digits
            while clean_name and clean_name[0].isdigit():
                clean_name = clean_name[1:]
            # Ensure it's not empty and is a valid identifier
            if clean_name and clean_name.isidentifier():
                return f"w_{clean_name}"

        # Fall back to sequential naming
        self._widget_counter += 1
        return f"widget_{self._widget_counter}"

    def push_variable(self, name: str, value: Any) -> None:
        """Push a variable to the kernel namespace.

        Args:
            name: Variable name.
            value: Variable value.
        """
        if self._kernel_manager is None:
            logger.warning("Cannot push variable: kernel not available")
            return

        kernel = self._kernel_manager.kernel
        kernel.shell.push({name: value})
        logger.debug("Pushed variable to namespace: {}", name)

    def run_agent_cell(self, code: str, capture_output: bool = True):
        """Run an agent's code in the shell without touching the console's input.

        Returns ``(ExecutionResult, stdout, stderr)``; the streams are empty
        unless captured. The kernel's own output for the cell is tagged with
        AGENT_SESSION (so the console drops it) and a compact record is shown
        above the prompt instead. Main thread only.
        """
        import io
        from contextlib import nullcontext, redirect_stderr, redirect_stdout

        from jupyter_client.session import Session

        kernel = self._kernel_manager.kernel
        shell = kernel.shell
        parent = Session(session=AGENT_SESSION, username="agent").msg(
            "execute_request", {"code": code})
        saved_parent = kernel.get_parent("shell")
        saved_ident = getattr(kernel, "_shell_parent_ident", None)
        saved_ident = saved_ident.get() if saved_ident is not None else []
        out, err = io.StringIO(), io.StringIO()
        count = shell.execution_count
        kernel.set_parent([], parent, "shell")
        try:
            with (redirect_stdout(out) if capture_output else nullcontext(),
                  redirect_stderr(err) if capture_output else nullcontext()):
                result = shell.run_cell(code, store_history=True)
        finally:
            kernel.set_parent(saved_ident, saved_parent, "shell")
            stdout, stderr = out.getvalue(), err.getvalue()
        try:
            self._show_agent_cell(code, count, result, stdout + stderr)
        except Exception as e:  # never fail the agent's call over the record
            logger.debug("Could not show agent cell in the console: {}", e)
        return result, stdout, stderr

    def _show_agent_cell(self, code: str, count: int, result: Any, output: str) -> None:
        widget = self._jupyter_widget
        if widget is None:
            return
        error = None if result.success else (result.error_in_exec or result.error_before_exec)
        widget._append_html(
            agent_cell_html(code, count, result.result, output, error), before_prompt=True)
        update_prompt = getattr(widget, "_update_prompt", None)
        if callable(update_prompt):
            update_prompt(self._kernel_manager.kernel.shell.execution_count)

    def _on_clear(self) -> None:
        """Clear the console output."""
        if self._jupyter_widget:
            self._jupyter_widget.clear()
            logger.debug("IPython console cleared")

    def _on_reset_kernel(self) -> None:
        """Reset the IPython kernel by fully recreating it.

        In-process kernels don't support restart_kernel() properly,
        so we shut down and recreate the kernel from scratch.
        """
        if not self._qtconsole_available:
            return

        from qtconsole.inprocess import QtInProcessKernelManager

        # Stop existing client channels
        if self._kernel_client:
            try:
                self._kernel_client.stop_channels()
            except Exception as e:
                logger.warning("Error stopping kernel client: {}", e)

        # Shutdown existing kernel
        if self._kernel_manager:
            try:
                self._kernel_manager.shutdown_kernel()
            except Exception as e:
                logger.warning("Error shutting down kernel: {}", e)

        # Create fresh kernel manager and start kernel
        self._kernel_manager = QtInProcessKernelManager()
        self._kernel_manager.start_kernel()

        # Re-assert completer warning suppression for the fresh kernel.
        _suppress_provisional_completer_warning()

        # Setup namespace on fresh kernel
        kernel = self._kernel_manager.kernel
        self._setup_initial_namespace(kernel)

        # Create fresh client and start channels
        self._kernel_client = self._kernel_manager.client()
        self._kernel_client.start_channels()

        # Reconnect the Jupyter widget to the new kernel
        if self._jupyter_widget:
            self._jupyter_widget.kernel_manager = self._kernel_manager
            self._jupyter_widget.kernel_client = self._kernel_client

        # Reset widget counter
        self._widget_counter = 0

        ToastManager.get_instance().info("Kernel reset", "Namespace restored")
        logger.info("IPython kernel reset")

    def _on_closing(self) -> None:
        """Clean up when panel closes."""
        # Deactivate targeting if active
        if self._targeting_filter and self._targeting_filter.is_active:
            self._targeting_filter.deactivate()

        # Stop kernel client channels
        if self._kernel_client:
            try:
                self._kernel_client.stop_channels()
            except Exception as e:
                logger.warning("Error stopping kernel client: {}", e)

        # Shutdown kernel
        if self._kernel_manager:
            try:
                self._kernel_manager.shutdown_kernel()
            except Exception as e:
                logger.warning("Error shutting down kernel: {}", e)

        logger.info("IPython panel closed")

    # === Introspection API for MCP tools ===

    def _get_specific_introspection_data(self) -> dict[str, Any]:
        """Get panel-specific introspection data."""
        return {
            "qtconsole_available": self._qtconsole_available,
            "targeting_active": (
                self._targeting_filter.is_active if self._targeting_filter else False
            ),
            "widget_counter": self._widget_counter,
        }

    def _get_available_actions(self) -> list[dict[str, Any]]:
        """Get available actions for this panel."""
        base_actions = super()._get_available_actions()
        return base_actions + [
            {
                "name": "clear",
                "description": "Clear the console output",
                "method": "action_clear",
            },
            {
                "name": "reset_kernel",
                "description": "Reset the IPython kernel",
                "method": "action_reset_kernel",
            },
            {
                "name": "push_variable",
                "description": "Add a variable to the kernel namespace",
                "method": "push_variable",
                "params": {"name": "str", "value": "Any"},
            },
        ]

    def action_clear(self) -> bool:
        """Clear action handler for MCP tools."""
        self._on_clear()
        return True

    def action_reset_kernel(self) -> bool:
        """Reset kernel action handler for MCP tools."""
        self._on_reset_kernel()
        return True
