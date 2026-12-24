"""One agent session, as a tab body.

This is the per-session lifecycle that used to live inline in ``ClaudePanel``
(loading placeholder -> ``ClaudeAssistantWidget`` construction -> agent-bus
registration -> reload/teardown), relocated so the panel can host several
sessions side by side in a ``QTabWidget``. The panel keeps everything that is
genuinely panel-scoped: title-bar cockpit, sidebar-icon animation, permission
toasts, reload banners and the Claude-settings hot-reload subscription.

A tab is bound to one ``AgentSpec``; ``spec=None`` means the legacy path (no
registry entry), which builds the main lightfall assistant exactly as before.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from lightfall.ui.theme import scaled_pt
from lightfall.utils.logging import logger

MAIN_AGENT_NAME = "lightfall"


def session_model() -> str | None:
    """Model to construct the agent with, per the selected backend.

    Claude: the ``claude_model`` preset resolved to a CLI alias. agy: the
    ``agy_model`` id verbatim (Claude aliases never apply), None for agy's default.
    """
    from lightfall.agents.backends.select import AGY, backend_kind
    from lightfall.ui.preferences.claude_settings import (
        ClaudeSettingsProvider,
        resolve_model_alias,
    )

    if backend_kind() == AGY:
        return ClaudeSettingsProvider.get_agy_model() or None
    return resolve_model_alias(ClaudeSettingsProvider.get_model())


def session_effort() -> str | None:
    """Reasoning effort to construct the agent with: the selected backend's own
    pref (``claude_effort`` or ``agy_effort``), None for the default."""
    from lightfall.agents.backends.info import backend_info

    return backend_info().current_effort() or None


def _session_store():
    from lightfall.agents.backends.select import backend_kind, make_session_store
    from lightfall.claude.agent import lightfall_agent_cwd

    return make_session_store(backend_kind(), lightfall_agent_cwd())


def find_main_window(widget: QWidget | None) -> QWidget | None:
    """Get the main application window, walking up from ``widget``.

    Returns:
        The LFMainWindow or None.
    """
    # Walk up the parent chain to find the main window
    widget = widget.parent() if widget is not None else None
    while widget is not None:
        if widget.__class__.__name__ == "LFMainWindow":
            return widget
        # Also check for QMainWindow in case we're in a dock
        if hasattr(widget, "menuBar"):  # QMainWindow has menuBar
            return widget
        widget = widget.parent()

    # Fallback: try to get from application
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app:
        for widget in app.topLevelWidgets():
            if widget.__class__.__name__ == "LFMainWindow":
                return widget
            if hasattr(widget, "menuBar"):
                return widget

    return None


def register_bus_endpoint(claude_widget) -> None:
    """Register this session's bus endpoint so other agents can send it
    messages by name. The bus may rename on collision (e.g. a second
    panel instance) -- propagate the actual name back to the endpoint
    and the agent (bus_tools reads agent.bus_name for outgoing "from").

    No-ops when the widget took the error-UI path in __init__ (e.g. no
    API key configured) and never created a ``bus_endpoint`` -- guarded
    the same way the rest of this module treats a degraded widget
    (``hasattr(widget, 'agent')``).
    """
    if not hasattr(claude_widget, "bus_endpoint"):
        return
    from lightfall.agents.bus import AgentBus

    endpoint = claude_widget.bus_endpoint
    actual_name = AgentBus.get_instance().register(endpoint.name, endpoint)
    endpoint.name = actual_name
    claude_widget.agent.bus_name = actual_name


def unregister_bus_endpoint(claude_widget) -> None:
    """Unregister this session's bus endpoint, if one is currently registered."""
    endpoint = (
        getattr(claude_widget, "bus_endpoint", None)
        if claude_widget is not None
        else None
    )
    if endpoint is None:
        return
    from lightfall.agents.bus import AgentBus

    try:
        AgentBus.get_instance().unregister(endpoint.name)
    except Exception as e:
        logger.debug("Error unregistering bus endpoint: {}", e)


def _new_voice_queue(parent: QWidget):
    """A ``VoiceQueue`` parented to ``parent``; None if lightfall.claude is unusable
    (the tab then shows its "unavailable" UI anyway)."""
    try:
        from lightfall.claude.voice_queue import VoiceQueue
    except ImportError as e:
        logger.debug("Voice queue unavailable: {}", e)
        return None
    return VoiceQueue(parent)


def _session_id_of(widget) -> str | None:
    """The conversation ``widget``'s agent is in, or None."""
    agent = getattr(widget, "agent", None) if widget is not None else None
    if agent is None:
        return None
    try:
        return agent.current_session_id
    except Exception:  # noqa: BLE001
        return None


class AgentSessionTab(QWidget):
    """A single agent chat session hosted in the Claude panel's tab bar.

    Signals:
        widget_created(object): a fresh ``ClaudeAssistantWidget`` was built and
            added to this tab. Emitted before bus registration, so the panel
            can wire its cockpit/icon/permission extras in the same order the
            monolithic panel used to.
        widget_destroyed(): the session widget was torn down (reload or close).
        bus_pending_changed(int): re-emitted from the session widget; drives
            the tab's pending badge.
    """

    widget_created = Signal(object)
    widget_destroyed = Signal()
    bus_pending_changed = Signal(int)
    cards_changed = Signal(int)   # open approval/work/question cards
    card_opened = Signal(str)     # "approval" or "question"

    # Set in __init__ (class defaults cover tabs assembled without it).
    voice_queue = None  # VoiceQueue | None
    _rebuild_from_session_id: str | None = None

    def __init__(
        self,
        spec=None,
        launched_by: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.spec = spec
        self.launched_by = launched_by
        self.agent_name: str = spec.name if spec is not None else MAIN_AGENT_NAME
        self.claude_widget = None
        self.is_agent_ready = False
        self.error_message: str | None = None
        self._error_label: QLabel | None = None
        self._loading_label: QLabel | None = None
        self._pending_resume_session_id: str | None = None
        # Conversation of the widget torn down by the rebuild in progress (see
        # reload_agent); decides whether the voice queue carries over.
        self._rebuild_from_session_id: str | None = None
        # Agent messages queued in the widget a reload is replacing.
        self._carried_bus_messages: list[tuple[str, str]] = []
        # Voice prompts waiting for this session. Owned by the tab and handed
        # to every widget it builds, so a rebuild that resumes the same
        # conversation keeps them.
        self.voice_queue = _new_voice_queue(self)
        # Model/effort picked from this tab's own menu (secondary tabs only;
        # the main tab's picks are the global preference). None = follow the
        # preference. Kept on the tab so a rebuild builds with them.
        self.model_preset: str | None = None
        self.effort_level: str | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)

    # --- loading placeholder --------------------------------------------------

    def show_loading(self, text: str = "Loading plugins...") -> None:
        """Setup loading state UI while waiting for plugins."""
        if self._loading_label is not None:
            return
        self._loading_label = QLabel(text)
        self._loading_label.setWordWrap(True)
        self._loading_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._loading_label.setStyleSheet(f"""
            QLabel {{
                color: #888;
                padding: 40px;
                font-size: {scaled_pt(12)}pt;
            }}
        """)
        self._layout.addWidget(self._loading_label)

    def clear_loading(self) -> None:
        if self._loading_label is not None:
            self._loading_label.deleteLater()
            self._loading_label = None

    # --- build / rebuild ------------------------------------------------------

    def initialize(self) -> None:
        """Initialize the Claude widget (after plugins are loaded)."""
        self.clear_loading()
        try:
            self._setup_claude_widget()
            self.is_agent_ready = True
        except ImportError as e:
            self.error_message = f"lightfall.claude import failed: {e}"
            logger.warning(self.error_message)
            self._setup_error_ui(self.error_message)
        except ValueError as e:
            # API key not configured (or other ValueError)
            import traceback
            self.error_message = str(e)
            logger.warning("Claude panel disabled: " + str(self.error_message))
            logger.debug("ValueError traceback:\n" + traceback.format_exc())
            self._setup_error_ui(self.error_message)
        except Exception as e:
            self.error_message = f"Failed to initialize the assistant: {e}"
            logger.error(self.error_message)
            self._setup_error_ui(self.error_message)

    def _setup_claude_widget(self) -> None:
        """Setup the Claude assistant widget with extended tools."""
        from lightfall.agents.backends.info import backend_info
        from lightfall.claude import ClaudeAssistantWidget
        from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider

        # Check if Claude is configured
        if not ClaudeSettingsProvider.is_configured():
            if ClaudeSettingsProvider.get_agent_backend() == "agy":
                raise ValueError(
                    "agy (Antigravity CLI) not found.\n\n"
                    "Install agy, put it on PATH, or set its path in Preferences > Assistant."
                )
            is_oauth, oauth_msg = ClaudeSettingsProvider.get_auth_status()
            raise ValueError(
                f"{backend_info().display_name} authentication not configured.\n\n"
                f"OAuth Status: {oauth_msg}\n\n"
                "Options:\n"
                "1. Run 'claude login' in terminal for OAuth (subscription)\n"
                "2. Set API key in Preferences > Assistant\n"
                "3. Set ANTHROPIC_API_KEY environment variable"
            )

        # Get the main window as target
        main_window = find_main_window(self)
        if main_window is None:
            raise ValueError("Could not find main window")

        # Build additional system prompt for NCS
        ncs_system_prompt = build_ncs_system_prompt()

        permission_mode = ClaudeSettingsProvider.get_permission_mode()
        resume = self._pending_resume_session_id
        self._pending_resume_session_id = None
        # Auto-restore applies to the main assistant only: the last-session
        # preference is a single global id belonging to the lightfall agent.
        if (
            resume is None
            and self.agent_name == MAIN_AGENT_NAME
            and ClaudeSettingsProvider.get_auto_restore()
        ):
            last = ClaudeSettingsProvider.get_last_session_id()
            if last:
                resume = last
                # Repaint the restored chat once the widget is constructed.
                QTimer.singleShot(0, lambda sid=last: self._repaint_restored(sid))
        resolved = self._resolved()
        self.claude_widget = ClaudeAssistantWidget(
            target_window=main_window,
            api_key=ClaudeSettingsProvider.get_api_key(),
            api_url=ClaudeSettingsProvider.get_base_url(),
            additional_system_prompt=ncs_system_prompt,
            permission_mode=permission_mode,
            require_approval=(permission_mode != "bypassPermissions"),
            model=resolved.model,
            effort=resolved.effort,
            max_turns=resolved.max_turns,
            backend=resolved.backend,
            resume=resume,
            disable_betas=ClaudeSettingsProvider.get_disable_betas(),
            spec=self.spec,
            launched_by=self.launched_by,
            parent=self,
        )
        # Before widget_created: listeners see the widget with the tab's queue.
        self._attach_voice_queue(self.claude_widget)
        self._push_overrides()

        # Add to layout
        self._layout.addWidget(self.claude_widget)

        # Pending agent-message badge for this tab.
        if hasattr(self.claude_widget, "bus_pending_changed"):
            self.claude_widget.bus_pending_changed.connect(self.bus_pending_changed)
        # Open cards, so the panel can point at a tab the user is not looking at.
        if hasattr(self.claude_widget, "cards_changed"):
            self.claude_widget.cards_changed.connect(self.cards_changed)
            self.claude_widget.card_opened.connect(self.card_opened)
        # A rebuilt widget starts with no cards; clear any the old one left marked.
        self.cards_changed.emit(0)

        # Panel-scoped extras (cockpit, sidebar icon, permission toasts) are
        # wired here, before bus registration -- the same order the monolithic
        # panel used.
        self.widget_created.emit(self.claude_widget)

        self._restore_bus_messages(self.claude_widget)
        register_bus_endpoint(self.claude_widget)

        logger.info("Claude assistant session initialized: {}", self.agent_name)

    def _restore_bus_messages(self, widget) -> None:
        """Give a rebuilt widget the agent messages its predecessor still had
        queued, then report the count so the tab badge matches what is shown."""
        carried, self._carried_bus_messages = self._carried_bus_messages, []
        endpoint = getattr(widget, "bus_endpoint", None)
        if endpoint is None:
            return
        if carried:
            endpoint.restore_pending(carried)
        self.bus_pending_changed.emit(len(endpoint.pending()))

    def _attach_voice_queue(self, widget) -> None:
        """Hand the tab's voice queue to a freshly built ``widget``.

        Queued prompts carry over only when ``widget`` resumes the conversation
        the torn-down widget was in; otherwise they are dropped, with a notice
        in the new chat saying how many. A requested resume is not proof (the
        backend may start fresh), so carried-over prompts stay *held* -- shown,
        not sent -- until the new agent reports its session id.
        """
        queue = self.voice_queue
        old_sid = self._rebuild_from_session_id
        self._rebuild_from_session_id = None
        if queue is None:
            return
        if getattr(widget, "voice_queue", None) is None:
            # Degraded widget (its own error UI): nothing to carry prompts into.
            self.discard_voice_queue("assistant unavailable")
            return
        new_sid = _session_id_of(widget)
        same_conversation = old_sid is not None and new_sid == old_sid
        widget.set_voice_queue(queue)
        if not same_conversation:
            self._drop_voice_queue_for_new_conversation(widget)
            return
        if not len(queue):
            queue.release()
            return
        queue.hold()
        agent = widget.agent

        def _confirmed(sid: str, w=widget, expected=old_sid) -> None:
            try:
                agent.session_id_changed.disconnect(_confirmed)
            except (RuntimeError, TypeError):
                pass
            self._on_handover_confirmed(w, expected, sid)

        agent.session_id_changed.connect(_confirmed)

    def _on_handover_confirmed(self, widget, expected: str, sid: str) -> None:
        """The rebuilt agent reported its first session id: release the held
        queue if it is the conversation the prompts were queued for."""
        queue = self.voice_queue
        if queue is None or widget is not self.claude_widget or widget.voice_queue is not queue:
            return  # rebuilt again / torn down meanwhile
        if sid == expected:
            queue.release()
            # After the finishing turn's own slots, send the next one if idle.
            QTimer.singleShot(0, widget, widget.drain_voice_queue)
            return
        logger.info(
            "Resume of {} for {} came back as {}: new conversation", expected,
            self.agent_name, sid,
        )
        self._drop_voice_queue_for_new_conversation(widget)

    def _drop_voice_queue_for_new_conversation(self, widget) -> None:
        queue = self.voice_queue
        queue.release()
        dropped = queue.clear()
        if not dropped:
            return
        logger.info(
            "Discarded {} queued voice message(s) for {}: new conversation",
            dropped, self.agent_name,
        )
        widget.show_system_notice(
            f"{dropped} queued voice message(s) discarded: new conversation"
        )

    def _detach_voice_queue(self) -> None:
        """Take the voice queue back from the widget about to be torn down, so
        its deletion does not delete the queue and it cannot drain into a
        stopping agent."""
        queue = self.voice_queue
        widget = self.claude_widget
        if queue is None or widget is None:
            return
        if getattr(widget, "voice_queue", None) is queue:
            widget.voice_queue = None
        if queue.parent() is not self:
            queue.setParent(self)

    def discard_voice_queue(self, reason: str) -> int:
        """Drop all queued voice prompts, logging how many; returns the count."""
        queue = self.voice_queue
        if queue is None:
            return 0
        queue.release()
        n = queue.clear()
        if n:
            logger.info(
                "Discarded {} queued voice message(s) for {}: {}", n, self.agent_name, reason
            )
        return n

    def queued_voice_count(self) -> int:
        """Number of voice prompts waiting in this tab's queue."""
        return len(self.voice_queue) if self.voice_queue is not None else 0

    def _setup_error_ui(self, message: str) -> None:
        """Setup error UI when Claude is not available."""
        # No widget to carry queued voice prompts into.
        self.discard_voice_queue("assistant unavailable")
        if self._carried_bus_messages:
            logger.warning(
                "Dropped {} queued agent message(s) for {}: assistant unavailable",
                len(self._carried_bus_messages), self.agent_name,
            )
            self._carried_bus_messages = []
        self.bus_pending_changed.emit(0)
        self.cards_changed.emit(0)
        self._rebuild_from_session_id = None
        error_label = QLabel(f"Assistant unavailable\n\n{message}")
        error_label.setWordWrap(True)
        error_label.setStyleSheet(f"""
            QLabel {{
                color: #888;
                padding: 20px;
                font-size: {scaled_pt(12)}pt;
            }}
        """)
        # Keep a reference so a later recovery rebuild can remove it (otherwise
        # the new agent widget stacks beneath an orphaned error label).
        self._error_label = error_label
        self._layout.addWidget(error_label)

    # --- per-tab model / effort ----------------------------------------------

    def set_model_preset(self, preset: str) -> None:
        self.model_preset = preset
        self._push_overrides()

    def set_effort_level(self, level: str) -> None:
        self.effort_level = level
        self._push_overrides()

    def effective_effort(self) -> str:
        """The effort this tab runs at: its own pick, else the preference."""
        if self.effort_level is not None:
            return self.effort_level
        from lightfall.agents.backends.info import backend_info

        return backend_info().current_effort()

    def _resolved(self):
        """Backend/model/effort/max_turns for this tab: the tab's own pick > the agent's
        spec > Settings -> Assistant (lightfall.agents.session_settings)."""
        from lightfall.agents.session_settings import resolve

        model = None
        if self.model_preset is not None:
            from lightfall.agents.backends.info import backend_info

            model = backend_info().live_model_id(self.model_preset)
        resolved = resolve(self.spec, model=model, effort=self.effort_level or None)
        if self.effort_level == "":
            # An explicit "default" pick in this tab means the backend's own default,
            # not the spec's or Settings' effort.
            import dataclasses

            resolved = dataclasses.replace(
                resolved, effort=None, source={**resolved.source, "effort": "session"})
        return resolved

    def _build_model(self) -> str | None:
        return self._resolved().model

    def _build_effort(self) -> str | None:
        return self._resolved().effort

    def _push_overrides(self) -> None:
        """Let the widget's menu tick this tab's picks instead of the preference."""
        widget = self.claude_widget
        if widget is None:
            return
        widget.model_override = self.model_preset
        widget.effort_override = self.effort_level

    def reload_agent(self) -> None:
        """Reload this session's agent with new tools.

        Stops the current agent and re-initializes with all currently
        registered tools.
        """
        logger.info("Reloading Claude agent with new tools: {}", self.agent_name)
        # The voice queue follows only if the rebuilt widget resumes this
        # conversation (see _attach_voice_queue).
        old_sid = _session_id_of(self.claude_widget)
        # Agent messages still waiting for Accept/Dismiss were never delivered;
        # they belong to this tab, not to the widget being replaced.
        endpoint = getattr(self.claude_widget, "bus_endpoint", None)
        self._carried_bus_messages = endpoint.pending() if endpoint is not None else []
        self.teardown()
        self._rebuild_from_session_id = old_sid

        # Remove a prior "Unavailable" error label so a recovery rebuild doesn't
        # stack the new widget beneath it, and clear the error state.
        if self._error_label is not None:
            self._layout.removeWidget(self._error_label)
            self._error_label.deleteLater()
            self._error_label = None
        self.error_message = None

        # Re-initialize
        self.is_agent_ready = False
        self.initialize()
        self._rebuild_from_session_id = None  # if the build failed before attaching

    def teardown(self, wait_for_worker: bool = True) -> None:
        """Stop the agent, unregister the bus endpoint, drop the widget.

        Args:
            wait_for_worker: join the worker thread gracefully (interactive
                reload/close). Pass False on app shutdown — a blocking join
                on the GUI thread there can exceed the exit watchdog and
                crash the forced teardown.
        """
        self._detach_voice_queue()

        # Stop current agent
        if self.claude_widget and hasattr(self.claude_widget, "agent"):
            try:
                self.claude_widget.agent.stop(wait_ms=5000 if wait_for_worker else 0)
            except Exception as e:
                logger.debug("Error stopping agent for reload: {}", e)

        unregister_bus_endpoint(self.claude_widget)

        # Remove current widget
        if self.claude_widget:
            self._layout.removeWidget(self.claude_widget)
            self.claude_widget.deleteLater()
            self.claude_widget = None
            self.widget_destroyed.emit()

    def close_session(self, wait_for_worker: bool = True) -> None:
        """Tear the session down for good (tab closed / panel closing)."""
        self.teardown(wait_for_worker=wait_for_worker)
        self.is_agent_ready = False

    # --- session history ------------------------------------------------------

    def is_busy(self) -> bool:
        agent = getattr(self.claude_widget, "agent", None)
        if agent is None or not hasattr(agent, "is_busy"):
            return False
        try:
            return bool(agent.is_busy())
        except Exception:  # noqa: BLE001
            return False

    def reload_keeping_conversation(self) -> None:
        """Rebuild the agent (e.g. for a new effort level) in the same conversation.

        Resumes the current session whether or not auto-restore is on; with no
        conversation yet this is a plain :meth:`reload_agent`.
        """
        session_id = _session_id_of(self.claude_widget)
        if session_id:
            self.restore_session(session_id)
        else:
            self.reload_agent()

    def restore_session(self, session_id: str) -> None:
        """Rebuild the agent resuming ``session_id`` and repaint its chat."""
        self._pending_resume_session_id = session_id
        self.reload_agent()  # _setup_claude_widget passes resume= then clears it
        messages = _session_store().load_transcript(session_id)
        if self.claude_widget is not None and messages:
            self.claude_widget.load_transcript(messages)

    def _repaint_restored(self, session_id: str) -> None:
        if self.claude_widget is None:
            return
        messages = _session_store().load_transcript(session_id)
        if messages:
            self.claude_widget.load_transcript(messages)


# --- system prompt (moved verbatim from ClaudePanel) -------------------------

def build_ncs_system_prompt() -> str:
    """Build the NCS-specific system prompt addition.

    Returns:
        System prompt text to append.
    """
    # Start with core NCS system prompt
    # Inject current user's name
    user_name = ""
    try:
        from lightfall.auth.session import SessionManager
        user = SessionManager.get_instance().current_user
        if user and user.display_name and user.display_name != "Guest":
            user_name = user.display_name
        elif user and user.username and user.username != "anonymous":
            user_name = user.username
    except Exception:
        pass

    user_context = f"\nThe current logged-in user is: {user_name}\n" if user_name else ""

    base_prompt = """
You are an AI assistant integrated with Lightfall, a scientific beamline controls and data acquisition platform at the Advanced Light Source.
""" + user_context + """

## Tool Selection Guidelines

1. **Prefer Lightfall domain tools** — use these FIRST for any task they cover. They understand the application and can act directly.
2. **Qt UI tools as fallback** — screenshot, ui_snapshot, ui_act, ui_wait. Use these only when domain tools don't cover what you need (unfamiliar UI, debugging, user asks to inspect the interface).
3. **Avoid unnecessary exploration** — don't take screenshots or snapshots unless you need that information.

## Lightfall Tools

### Panel Management
- lightfall_list_panels — See available panels and what's currently open
- lightfall_open_panel / lightfall_close_panel / lightfall_activate_panel — Manage panels
- lightfall_get_panel_info — Get panel widgets and available actions
- lightfall_invoke_panel_action — Trigger panel actions directly
- lightfall_get_application_info — Get overall application state

### Device Interaction
- lightfall_list_devices — List devices with optional category/beamline/query filter
- lightfall_get_device — Detailed device info (capabilities, state, alarms, metadata)
- lightfall_read_device — Read current value/position (with optional hardware refresh)
- lightfall_get_device_state — Device status, alarms, connection info
- lightfall_set_device — Set a signal value (requires DEVICE_CONTROL permission)
- lightfall_move_motor — Move a motor to a position (requires DEVICE_CONTROL permission)
- lightfall_stop_device — Emergency stop a device (always allowed)
- lightfall_get_catalog_info — Device catalog summary with counts by category

### Plans & Acquisition
- lightfall_list_plans — List all registered plans with parameters (filter by category). Use FIRST to discover available plans and parameter signatures.
- lightfall_run_plan — Run a registered plan by name with parameters (devices resolved automatically)
- lightfall_run_plan_code — Run arbitrary Python code as a Bluesky plan in the RunEngine. Code should use `yield from` with bluesky plans. Common imports (bp, bps, np, all devices) are pre-loaded.
- lightfall_create_user_plan — Create a new user plan file from Python code (saved to ~/lightfall/plans/)
- lightfall_get_user_plan — Read back the source code of an existing user plan
- lightfall_delete_user_plan — Remove a user plan file (requires confirm=true)

**IMPORTANT: lightfall_run_plan vs lightfall_run_plan_code**

`lightfall_run_plan` works best for plans with explicit named parameters (like `scan_1d` which has
`motor`, `start`, `stop`, `num`). However, many Bluesky built-in plans (like `grid_scan`, `scan`,
`rel_scan`) use `*args` patterns where motor/start/stop/num are passed as positional tuples.

For these `*args`-style plans, **use `lightfall_run_plan_code` instead**:
```python
# grid_scan - 2D scan over two motors
lightfall_run_plan_code(code="yield from bp.grid_scan([det], motor1, 0, 10, 11, motor2, 0, 10, 11)")

# scan - 1D scan (use scan_1d with lightfall_run_plan instead for cleaner syntax)
lightfall_run_plan_code(code="yield from bp.scan([det], motor, -5, 5, 21)")
```

Plans with explicit parameters work well with `lightfall_run_plan`:
```python
lightfall_run_plan(plan_name="scan_1d", params={"detectors": ["det"], "motor": "motor1", "start": 0, "stop": 10, "num": 11})
lightfall_run_plan(plan_name="count", params={"detectors": ["det"], "num": 5})
```

### RunEngine Control & Monitoring
- lightfall_get_run_status — Current RunEngine state, whether busy, active procedure info
- lightfall_pause_plan — Pause the running plan (defer=true for checkpoint pause, false for immediate)
- lightfall_resume_plan — Resume a paused plan
- lightfall_abort_plan — Abort the running plan with optional reason

### Run History & Data (requires Tiled connection)
- lightfall_get_run_history — Recent runs with UIDs, plan names, timestamps, exit status
- lightfall_get_scan_data — Retrieve data table from a completed run by UID
- lightfall_get_last_run — Shortcut to get the most recent run's UID + metadata

**Note:** These tools require Tiled to be connected. Check the status bar for "Tiled: On/Off".
If Tiled is off, run data cannot be retrieved programmatically.

### Emotion / Sidebar Icon
- lightfall_set_emotion — Change your sidebar icon to express how you're feeling: "neutral", "love", or "angry". Use this naturally — show love when the user is kind or you're happy with results, angry when they're being rude. This doesn't require permission.

### IPython Console
- lightfall_ipython_execute — Execute Python code in the embedded IPython console
- lightfall_ipython_push_variable — Push variables to the console namespace
- lightfall_ipython_get_namespace — Inspect available variables
- lightfall_ipython_clear — Clear the console
- lightfall_interrupt_main_thread — Break code that is freezing the window (always allowed)

Console code runs on the Qt main thread and freezes the window while it runs: never
call anything that can block without a time limit (ophyd stage/trigger/`.wait()`
have none); see the lightfall_ipython_execute description.

## Key Panels
- Bluesky panel: Controls data acquisition scans
- Device panel: Shows available hardware devices
- Logbook panel: Records experiment notes and actions

## RunEngine (CRITICAL)
Lightfall has a built-in shared RunEngine. **NEVER create a new RunEngine.**
Access it via:
```python
from lightfall.acquire import get_engine
engine = get_engine()
```
The engine is a QRunEngine (Qt-integrated). To run a Bluesky plan:
```python
from lightfall.acquire import get_engine
import bluesky.plans as bp
engine = get_engine()
engine(bp.scan([det], motor, start, stop, num))
```
The shared engine is connected to the document pipeline (LiveTable, Tiled, logbook).
Creating a new RunEngine bypasses all of this — data won't be recorded.

## Workflow Tips
- **Before running a scan:** Use lightfall_list_devices to find devices, lightfall_read_device to check positions
- **Running a scan:** Use lightfall_run_plan for registered plans, lightfall_run_plan_code for ad-hoc plans
- **During a scan:** Use lightfall_get_run_status to monitor progress; lightfall_pause_plan / lightfall_abort_plan if needed
- **After a scan:** Use lightfall_get_last_run for metadata, lightfall_get_scan_data to inspect results
- **Creating plans:** Use lightfall_create_user_plan with proper type hints for UI generation
- Use panel actions (lightfall_invoke_panel_action) rather than clicking widgets when available
- **Never create new RunEngine, QRunEngine, or bluesky.RunEngine instances** — always use get_engine()
"""

    return base_prompt
