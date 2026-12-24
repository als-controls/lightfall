"""Permission manager for coordinating tool approval between threads."""

import asyncio
import threading
import uuid
from typing import Any

from PySide6.QtCore import QObject, QSettings, Signal

from lightfall.agents.tooling import tool_id

#: What the agent is told when a tool call is refused by "stop after this step".
STOP_AFTER_STEP_MESSAGE = (
    "The operator pressed 'Stop after this step'. The action that was running "
    "was allowed to finish; do not start any further action or retry this one. "
    "Briefly report what was done and what remains, then stop."
)

#: Sent to the agent as an operator message when the backend takes one mid-turn,
#: so it hears the request from the user and not only from a refused tool call.
STOP_AFTER_STEP_NOTE = (
    "[Lightfall] The operator pressed 'Stop after this step' in the assistant "
    "panel. Let the action in progress finish, do not start any further action, "
    "and briefly report what was done and what remains. Further tool calls in "
    "this turn are refused."
)


def tool_result_failed(payload: Any) -> bool:
    """Whether a tool result reports failure: an error result, or a JSON body with
    ``"success": false`` (how the device tools report a refused or failed action)."""
    import json

    if not isinstance(payload, dict):
        return False
    if payload.get("is_error"):
        return True
    content = payload.get("content")
    if isinstance(content, list):
        content = "".join(
            str(b.get("text", "")) if isinstance(b, dict) else str(getattr(b, "text", ""))
            for b in content)
    if not isinstance(content, str):
        return False
    try:
        body = json.loads(content)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("success") is False


class PermissionManager(QObject):
    """
    Manages tool permissions and user preferences.

    This class coordinates between the background worker thread (running
    async Claude operations) and the main Qt thread (displaying UI).

    Thread Safety:
        - permission_requested signal is emitted from worker thread
        - Qt handles cross-thread signal delivery automatically
        - respond() is called from main thread, uses call_soon_threadsafe
          to wake the waiting coroutine

    Signals:
        permission_requested(str, str, dict): Emitted when a tool needs approval
            (request_id, tool_name, tool_input)
        auto_approvals_changed(set): Emitted when auto-approval list changes
    """

    # Signals
    permission_requested = Signal(str, str, dict)  # request_id, tool_name, tool_input
    # A request ended without an answer (timed out, or its waiter was cancelled):
    # the UI must drop its approval card. request_id
    permission_expired = Signal(str)
    question_requested = Signal(str, list)  # request_id, questions
    auto_approvals_changed = Signal(set)  # Current set of auto-approved tools
    grant_changed = Signal(object)  # the session's work Grant (active or just ended), or None
    work_approval_requested = Signal(str, dict)  # request_id, proposal view for the card

    # File-edit tools auto-approved when permission_mode == "acceptEdits"
    # (matches the Claude Agent SDK's own acceptEdits semantics).
    EDIT_TOOLS = frozenset({
        "Edit", "edit",
        "Write", "write",
        "NotebookEdit", "notebook_edit",
        "MultiEdit", "multi_edit",
    })

    # Default read-only tools that are auto-approved (whitelist design).
    # Only tools explicitly listed here skip the approval prompt.
    # Everything else requires user approval.
    DEFAULT_AUTO_APPROVED = frozenset({
        # Claude Code SDK built-in tools (read-only)
        "Read", "read",
        "Glob", "glob",
        "Grep", "grep",
        "LS", "ls",
        "ListFiles", "list_files",
        # Loads tool descriptions only; the tools it finds still ask.
        "ToolSearch",
        # Qt inspection tools
        tool_id("qt", "screenshot"),
        tool_id("qt", "ui_snapshot"),
        tool_id("qt", "ui_wait"),
        tool_id("qt", "get_recent_logs"),
        tool_id("qt", "get_diagnostics"),
        # Read-only Lightfall tools (per-plugin namespaces after SDK-native migration).
        # LFCoreToolPlugin is manifest-driven via ToolRegistry (lightfall_core_tools server).
        tool_id("lightfall_core_tools", "lightfall_list_panels"),
        tool_id("lightfall_core_tools", "lightfall_get_panel_info"),
        tool_id("lightfall_core_tools", "lightfall_get_application_info"),
        tool_id("lightfall_core_tools", "lightfall_set_emotion"),
        # device_tools agent
        tool_id("device_tools", "lightfall_list_devices"),
        tool_id("device_tools", "lightfall_get_device"),
        tool_id("device_tools", "lightfall_read_device"),
        tool_id("device_tools", "lightfall_get_device_state"),
        tool_id("device_tools", "lightfall_get_catalog_info"),
        # checkpoint_tools agent (restore moves hardware, so it still asks)
        tool_id("checkpoint_tools", "lightfall_list_checkpoints"),
        tool_id("checkpoint_tools", "lightfall_create_checkpoint"),
        tool_id("checkpoint_tools", "lightfall_compare_checkpoint"),
        # logbook_tools agent (read-only)
        tool_id("logbook_tools", "lightfall_read_logbook"),
        # plan_tools agent
        tool_id("plan_tools", "lightfall_list_plans"),
        tool_id("plan_tools", "lightfall_get_user_plan"),
        # engine_tools agent
        tool_id("engine_tools", "lightfall_get_run_status"),
        tool_id("engine_tools", "lightfall_get_run_history"),
        tool_id("engine_tools", "lightfall_get_scan_data"),
        tool_id("engine_tools", "lightfall_get_last_run"),
        tool_id("engine_tools", "lightfall_wait_for_idle"),
        # ipython_tools agent
        tool_id("ipython_tools", "lightfall_ipython_get_namespace"),
        # The work proposal tool shows its own card (lightfall.agents.work_tools).
        tool_id("work", "lightfall_propose_work"),
        # Bare names (fallback for SDK that may dispatch without prefix)
        "lightfall_set_emotion",
    })

    def __init__(
        self,
        parent: QObject | None = None,
        permission_mode: str = "default",
    ):
        """
        Initialize the permission manager.

        Follows a whitelist design: all tools require approval by default.
        Only tools explicitly added to the auto-approved set skip the prompt.

        Args:
            parent: Parent QObject
            permission_mode: SDK permission mode. When 'acceptEdits', file-edit
                tools (Edit/Write/NotebookEdit/MultiEdit) are added to the
                auto-approved set, matching the SDK's own acceptEdits semantics.
        """
        super().__init__(parent)

        # Auto-approved tools — whitelist only (configurable by external UI)
        self._auto_approved: set[str] = set(self.DEFAULT_AUTO_APPROVED)
        if permission_mode == "acceptEdits":
            self._auto_approved |= self.EDIT_TOOLS

        # User's "Always Allow" choices (session-based, can be persisted)
        self._user_always_allowed: set[str] = set()

        # Pending permission requests
        self._stop_after_step = False
        #: Longest a tool call may wait on the user (a proposal or question card),
        #: for a backend that abandons a tool call sooner than the card would
        #: expire (agy: 3 minutes). None = each card's own limit.
        self.max_human_wait_s: float | None = None
        # Approved multi-step work (see lightfall.agents.work_grant). Checked on
        # the worker thread, ended from the GUI thread: guard with a lock.
        self._grant = None
        self._grant_lock = threading.Lock()
        self._grant_notes: dict[str, str] = {}  # request_id -> why a call is outside
        #: async (plan_name, params) -> PlanPreview.to_dict(); None = the real one.
        self.plan_previewer = None
        # Calls of the three coverable tools seen while a grant is in force
        # (tool_use_id -> (tool name, input key)), and the input keys of calls that
        # were refused: a refused call's error result is not a failed step.
        self._grant_calls: dict[str, tuple[str, str]] = {}
        self._grant_refused: list[str] = []
        self._watched_engine = None
        self._pending_work: dict[str, asyncio.Event] = {}
        self._pending_work_loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._work_responses: dict[str, tuple[bool, str]] = {}
        self._pending_requests: dict[str, asyncio.Event] = {}
        self._pending_loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._responses: dict[str, tuple[bool, str]] = {}  # (allowed, message)

        # Pending AskUserQuestion requests — parallel plumbing to permissions,
        # but the response is a free-form answers dict, not a (bool, str) pair.
        self._pending_questions: dict[str, asyncio.Event] = {}
        self._pending_question_loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._question_responses: dict[str, dict[str, str] | None] = {}

        # Agent name prompts are counted under in agent telemetry (set by
        # ClaudeAgent); None records nothing.
        self.telemetry_agent: str | None = None

        # Load saved preferences (but validate against whitelist policy)
        self._load_preferences()

    # --- Public API for external configuration ---

    @property
    def auto_approved_tools(self) -> set[str]:
        """
        Get current set of auto-approved tools.

        This includes both configured auto-approved tools and
        user's "Always Allow" choices.

        Returns:
            Set of tool names that are auto-approved
        """
        return self._auto_approved | self._user_always_allowed

    def set_auto_approved(self, tools: set[str]) -> None:
        """
        Set the base auto-approved tools.

        Called by external settings UI to configure which tools
        are auto-approved by default.

        Args:
            tools: Set of tool names to auto-approve
        """
        self._auto_approved = set(tools)
        self.auto_approvals_changed.emit(self.auto_approved_tools)

    def add_auto_approved(self, tools) -> None:
        """Auto-approve *tools* in this session only (e.g. a story verifier's read-only
        evidence tools). Not persisted and not shared with other sessions."""
        self._auto_approved |= set(tools)
        self.auto_approvals_changed.emit(self.auto_approved_tools)

    def add_always_allowed(self, tool_name: str) -> None:
        """
        Add tool to user's 'Always Allow' list (session-scoped).

        This approval is cleared on next application startup
        (whitelist design — tools must be re-approved each session).

        Args:
            tool_name: Name of tool to always allow
        """
        self._user_always_allowed.add(tool_name)
        self.auto_approvals_changed.emit(self.auto_approved_tools)

    def remove_always_allowed(self, tool_name: str) -> None:
        """
        Remove tool from user's 'Always Allow' list.

        Args:
            tool_name: Name of tool to remove
        """
        self._user_always_allowed.discard(tool_name)
        self.auto_approvals_changed.emit(self.auto_approved_tools)

    def clear_always_allowed(self) -> None:
        """Clear all user 'Always Allow' choices."""
        self._user_always_allowed.clear()
        self.auto_approvals_changed.emit(self.auto_approved_tools)

    def is_auto_approved(self, tool_name: str) -> bool:
        """
        Check if a tool is auto-approved.

        Args:
            tool_name: Name of the tool to check

        Returns:
            True if tool is auto-approved
        """
        return tool_name in self.auto_approved_tools

    # --- Permission request handling ---

    # --- Stop after this step ---

    @property
    def stop_after_step_requested(self) -> bool:
        """True while the operator's "stop after this step" holds for the turn."""
        return self._stop_after_step

    def request_stop_after_step(self) -> None:
        """Refuse every tool call from now until ``clear_stop_after_step``.

        The call already running finishes; nothing new starts. Requests waiting
        on an approval card are for calls that have not started, so they are
        refused as well. Safe from any thread (a plain flag, read on the worker).
        """
        self._stop_after_step = True
        self.end_grant("Stop after this step was pressed")
        for request_id in list(self._pending_work.keys()):
            self._wake_work(request_id, (False, STOP_AFTER_STEP_MESSAGE))
        for request_id in list(self._pending_requests.keys()):
            self._responses[request_id] = (False, STOP_AFTER_STEP_MESSAGE)
            loop = self._pending_loops.get(request_id)
            event = self._pending_requests.get(request_id)
            if loop and event:
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

    def clear_stop_after_step(self) -> None:
        self._stop_after_step = False

    # --- Approved multi-step work (plan-then-approve) ---

    #: How long a plan preview may take before the call falls back to a card.
    PLAN_PREVIEW_TIMEOUT_S = 60.0
    #: How long a work proposal card waits for an answer.
    WORK_APPROVAL_TIMEOUT_S = 300.0

    _PROPOSE_TOOL = tool_id("work", "lightfall_propose_work")
    _MOVE_TOOLS = frozenset({
        tool_id("device_tools", "lightfall_move_motor"), "lightfall_move_motor"})
    _SET_TOOLS = frozenset({
        tool_id("device_tools", "lightfall_set_device"), "lightfall_set_device"})
    _RUN_PLAN_TOOLS = frozenset({
        tool_id("plan_tools", "lightfall_run_plan"), "lightfall_run_plan"})

    @property
    def active_grant(self):
        """The grant in force, or None."""
        grant = self._grant
        return grant if grant is not None and grant.active() else None

    def set_grant(self, grant) -> None:
        """Put an approved grant in force (one per session; replaces any other)."""
        self.end_grant("replaced by a newer approval")
        with self._grant_lock:
            self._grant = grant
            self._grant_calls.clear()
            self._grant_refused.clear()
        self._watch_engine()
        self.grant_changed.emit(grant)

    def end_grant(self, reason: str) -> bool:
        """End the grant in force, if any, and let go of it. True if there was one.

        A grant that ran out of time has already ended itself; this still announces
        it (once) so its card is filed.
        """
        with self._grant_lock:
            grant = self._grant
            self._grant = None
            if grant is not None:
                grant.end(reason)
        if grant is not None:
            self.grant_changed.emit(grant)
        return grant is not None

    # A failed step ends the grant: the procedure the user approved is no longer
    # the one running. Applies to any call of the three coverable tools while a
    # grant is in force, whether the grant or a card let it through.

    def _is_grant_tool(self, tool_name: str) -> bool:
        return (tool_name in self._MOVE_TOOLS or tool_name in self._SET_TOOLS
                or tool_name in self._RUN_PLAN_TOOLS)

    @staticmethod
    def _input_key(tool_name: str, tool_input: Any) -> str:
        import json

        try:
            return tool_name + json.dumps(tool_input, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            return tool_name + repr(tool_input)

    def _note_refused(self, tool_name: str, tool_input: Any) -> None:
        if self._grant is not None and self._is_grant_tool(tool_name):
            with self._grant_lock:
                self._grant_refused.append(self._input_key(tool_name, tool_input))

    def note_tool_call(self, tool_use_id: str, tool_name: str, tool_input: Any) -> None:
        """Remember a hardware call made while a grant is in force (for its result)."""
        if tool_use_id and self._grant is not None and self._is_grant_tool(tool_name):
            with self._grant_lock:
                self._grant_calls[tool_use_id] = (
                    tool_name, self._input_key(tool_name, tool_input))

    def note_tool_result(self, tool_use_id: str, payload: Any) -> None:
        """End the grant if this is the failed result of a remembered hardware call."""
        with self._grant_lock:
            call = self._grant_calls.pop(tool_use_id, None)
            if call is None or self._grant is None:
                return
            name, key = call
            if key in self._grant_refused:  # refused, so it never ran
                self._grant_refused.remove(key)
                return
        if tool_result_failed(payload):
            self.end_grant(f"{name.rsplit('__', 1)[-1]} failed")

    def _watch_engine(self) -> None:
        """End the grant when a run aborts or fails (connected once per engine)."""
        try:
            from lightfall.acquire.engine import peek_engine

            engine = peek_engine()
            if engine is None or engine is self._watched_engine:
                return
            engine.sigAbort.connect(lambda *_: self.end_grant("a run was aborted"))
            engine.sigException.connect(lambda *_: self.end_grant("a run failed"))
            self._watched_engine = engine
        except Exception as exc:  # noqa: BLE001 - watching is best effort
            from lightfall.utils.logging import logger

            logger.debug("work grant: cannot watch the engine: {}", exc)

    def grant_note(self, request_id: str) -> str:
        """Why the call behind an approval card is outside the approved work ('' if n/a)."""
        return self._grant_notes.get(request_id, "")

    async def _grant_decision(self, tool_name: str, tool_input: Any):
        """``Covered``, ``NotCovered`` or None (no grant / not a covered kind of tool).

        Fails closed: any error here means the call is not covered and asks as usual.
        """
        from lightfall.agents.work_grant import Covered, NotCovered

        grant = self._grant
        if grant is None or grant.ended is not None:
            return None
        try:
            args = tool_input if isinstance(tool_input, dict) else {}
            preview = None
            if tool_name in self._RUN_PLAN_TOOLS:
                with self._grant_lock:
                    first = grant.plan_bound(args.get("plan_name"))
                if isinstance(first, NotCovered):
                    self.grant_changed.emit(grant)
                    return first
                preview = await self._preview_for_grant(args)
                if isinstance(preview, NotCovered):
                    return preview
            elif tool_name not in self._MOVE_TOOLS and tool_name not in self._SET_TOOLS:
                return None
            with self._grant_lock:
                if tool_name in self._MOVE_TOOLS:
                    decision = grant.check_move(args.get("name"), args.get("position"))
                elif tool_name in self._SET_TOOLS:
                    decision = grant.check_set(args.get("name"), args.get("value"))
                else:
                    decision = grant.check_plan(args.get("plan_name"), preview)
                if isinstance(decision, Covered):
                    grant.consume(decision)
            if tool_name in self._RUN_PLAN_TOOLS:
                self._watch_engine()  # the engine may have been created since approval
        except Exception as exc:  # noqa: BLE001 - the check must never allow by accident
            from lightfall.utils.logging import logger

            logger.warning("work grant check failed for {}: {}", tool_name, exc)
            return NotCovered("the approved-work check could not be completed")
        if grant.ended is not None:  # an expiry noticed just now
            with self._grant_lock:
                if self._grant is grant:
                    self._grant = None
        self.grant_changed.emit(grant)  # usage, or the end
        return decision

    async def _preview_for_grant(self, args: dict):
        """The plan's preview dict, or ``NotCovered`` if it cannot be had in time."""
        from lightfall.agents.work_grant import NotCovered

        previewer = self.plan_previewer
        if previewer is None:
            from lightfall.plugins.agents.plan_tools import preview_registered_plan

            previewer = preview_registered_plan
        plan_name = args.get("plan_name")
        try:
            return await asyncio.wait_for(
                previewer(plan_name, args.get("params") or {}),
                timeout=self.PLAN_PREVIEW_TIMEOUT_S,
            )
        except TimeoutError:
            return NotCovered(f"plan {plan_name} took too long to preview")
        except Exception as exc:  # noqa: BLE001
            return NotCovered(f"plan {plan_name} could not be previewed: {exc}")

    def _human_wait(self, limit: float) -> float:
        cap = self.max_human_wait_s
        return limit if cap is None else min(limit, cap)

    async def request_work_approval(self, view: dict[str, Any]) -> tuple[bool, str]:
        """Show a work proposal card and wait for Approve / Decline.

        Returns ``(approved, reason)``; ``reason`` is the user's words on a decline,
        or why no answer came. Same plumbing as ``request_question``.
        """
        request_id = str(uuid.uuid4())
        event = asyncio.Event()
        self._pending_work[request_id] = event
        self._pending_work_loops[request_id] = asyncio.get_running_loop()
        self.work_approval_requested.emit(request_id, view)
        try:
            await asyncio.wait_for(
                event.wait(), timeout=self._human_wait(self.WORK_APPROVAL_TIMEOUT_S))
        except TimeoutError:
            self.permission_expired.emit(request_id)  # withdraw the card
            self._record_permission(self._PROPOSE_TOOL, False, "timed_out")
            return (False, "The user did not answer in time")
        finally:
            self._pending_work.pop(request_id, None)
            self._pending_work_loops.pop(request_id, None)
        response = self._work_responses.pop(request_id, (False, "No answer"))
        self._record_permission(self._PROPOSE_TOOL, response[0])
        return response

    def respond_to_work_approval(self, request_id: str, approved: bool,
                                 reason: str = "") -> None:
        """Answer a pending work proposal (from the card, on the GUI thread)."""
        self._wake_work(request_id, (bool(approved), reason))

    def has_pending_work_approval(self, request_id: str) -> bool:
        return request_id in self._pending_work

    def _wake_work(self, request_id: str, response: tuple[bool, str]) -> None:
        event = self._pending_work.get(request_id)
        loop = self._pending_work_loops.get(request_id)
        if event is None or loop is None:
            return
        self._work_responses[request_id] = response
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass

    def cancel_all_pending(self) -> None:
        """Cancel all pending permission requests.

        Denies all waiting requests, waking their coroutines.
        Called when the user cancels a query so pending approval
        dialogs don't block the cancellation.
        """
        self.end_grant("the turn was cancelled")
        for request_id in list(self._pending_work.keys()):
            self._wake_work(request_id, (False, "Cancelled by the user"))
        for request_id in list(self._pending_requests.keys()):
            self._responses[request_id] = (False, "Query cancelled by user")
            loop = self._pending_loops.get(request_id)
            event = self._pending_requests.get(request_id)
            if loop and event:
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass
        # Also wake pending question requests with a cancel response.
        for request_id in list(self._pending_questions.keys()):
            self._question_responses[request_id] = None
            loop = self._pending_question_loops.get(request_id)
            event = self._pending_questions.get(request_id)
            if loop and event:
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

    async def request_permission(
        self,
        tool_name: str,
        tool_input: dict[str, Any]
    ) -> tuple[bool, str]:
        """
        Request permission for a tool use.

        Called from the worker thread's async context. This method:
        1. Checks if tool is auto-approved
        2. If not, emits signal to UI and waits for response
        3. Returns the permission result

        Args:
            tool_name: Name of the tool requesting permission
            tool_input: The tool's input parameters

        Returns:
            Tuple of (allowed: bool, message: str)
        """
        if self._stop_after_step:
            self._record_permission(tool_name, False, "stop_after_step")
            return (False, STOP_AFTER_STEP_MESSAGE)

        # Check auto-approval first
        if self.is_auto_approved(tool_name):
            return (True, "")

        # Approved multi-step work: a call inside the envelope needs no card.
        from lightfall.agents.work_grant import Covered, NotCovered

        decision = await self._grant_decision(tool_name, tool_input)
        if isinstance(decision, Covered):
            self._record_permission(tool_name, True, "granted_by_proposal")
            return (True, "")

        # Generate request ID
        request_id = str(uuid.uuid4())
        if isinstance(decision, NotCovered):
            self._grant_notes[request_id] = decision.reason

        # Create event for waiting
        loop = asyncio.get_running_loop()
        event = asyncio.Event()

        self._pending_requests[request_id] = event
        self._pending_loops[request_id] = loop

        # Emit signal to main thread (Qt handles cross-thread delivery)
        self.permission_requested.emit(request_id, tool_name, tool_input)

        # Wait for response with timeout to prevent hanging if CLI dies. The
        # caller may also cancel this wait (e.g. agy's hook deadline); either
        # way an unanswered request is cleaned up and reported as expired.
        answered = False
        try:
            await asyncio.wait_for(event.wait(), timeout=300)  # 5 min timeout
            answered = True
        except TimeoutError:
            self._record_permission(tool_name, False, "timed_out")
            self._note_refused(tool_name, tool_input)
            return (False, "Permission request timed out")
        finally:
            self._pending_requests.pop(request_id, None)
            self._pending_loops.pop(request_id, None)
            self._grant_notes.pop(request_id, None)
            if not answered:
                self._responses.pop(request_id, None)
                self.permission_expired.emit(request_id)

        result = self._responses.pop(request_id, (False, "No response received"))
        self._record_permission(tool_name, result[0])
        if not result[0]:
            self._note_refused(tool_name, tool_input)
        return result

    def _record_permission(self, tool_name: str, allowed: bool, outcome: str = "") -> None:
        if not self.telemetry_agent:
            return
        try:
            from lightfall.agents.telemetry import AgentTelemetry

            AgentTelemetry.get_instance().record_permission(
                self.telemetry_agent, tool_name, allowed, outcome)
        except Exception:  # noqa: BLE001 - telemetry must never break a prompt
            pass

    def respond(
        self,
        request_id: str,
        allowed: bool,
        always: bool = False,
        message: str = ""
    ) -> None:
        """
        Respond to a permission request.

        Called from the main thread when user clicks a button.

        Args:
            request_id: The request ID to respond to
            allowed: Whether permission is granted
            always: If True and allowed, add tool to always-allowed list
            message: Optional message (used for deny reason)
        """
        if request_id not in self._pending_requests:
            # Request already handled or expired
            return

        # Store response
        self._responses[request_id] = (allowed, message)

        # If "Always Allow" was selected, add to the list
        # We need to get the tool name - it's not directly available here,
        # so we rely on the caller to handle that separately via add_always_allowed()

        # Wake up the waiting coroutine (thread-safe)
        loop = self._pending_loops.get(request_id)
        event = self._pending_requests.get(request_id)

        if loop and event:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # Loop already closed — clean up silently
                self._pending_requests.pop(request_id, None)
                self._pending_loops.pop(request_id, None)
                self._responses.pop(request_id, None)

    async def request_question(
        self, questions: list[dict[str, Any]]
    ) -> tuple[bool, dict[str, str]]:
        """Request the user to answer one or more multi-choice questions.

        Emits ``question_requested`` and waits for a response via
        ``respond_to_question``. Returns ``(answered, answers)`` where
        ``answered=False`` means the user cancelled.
        """
        request_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        event = asyncio.Event()

        self._pending_questions[request_id] = event
        self._pending_question_loops[request_id] = loop

        self.question_requested.emit(request_id, questions)

        answers = None
        try:
            await asyncio.wait_for(event.wait(), timeout=self._human_wait(300))
            answers = self._question_responses.get(request_id)
        except TimeoutError:
            pass
        finally:
            self._pending_questions.pop(request_id, None)
            self._pending_question_loops.pop(request_id, None)
            self._question_responses.pop(request_id, None)
            if answers is None:
                # Timed out, cancelled (task cancel or cancel_all_pending) or
                # dismissed by the user: withdraw the card. The widget ignores
                # ids whose card is already gone, so after a user cancel this
                # does nothing.
                self.permission_expired.emit(request_id)
        return (True, answers) if answers is not None else (False, {})

    def respond_to_question(
        self, request_id: str, answers: dict[str, str] | None
    ) -> None:
        """Provide answers to a pending question request.

        Pass ``answers=None`` to indicate the user cancelled.
        """
        if request_id not in self._pending_questions:
            return
        self._question_responses[request_id] = answers
        loop = self._pending_question_loops.get(request_id)
        event = self._pending_questions.get(request_id)
        if loop and event:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                self._pending_questions.pop(request_id, None)
                self._pending_question_loops.pop(request_id, None)
                self._question_responses.pop(request_id, None)

    def has_pending_request(self, request_id: str) -> bool:
        """
        Check if a request is still pending.

        Args:
            request_id: The request ID to check

        Returns:
            True if request is still pending
        """
        return request_id in self._pending_requests

    # --- Persistence ---

    def save_preferences(self) -> None:
        """Save user preferences to QSettings.

        Note: Under the whitelist design, persisted always-allowed tools
        are cleared on next startup. This save is only useful for
        within-session widget recreation (e.g., panel re-initialization).
        """
        settings = QSettings("ncs", "pyside-claude")
        settings.setValue(
            "permission/user_always_allowed",
            list(self._user_always_allowed)
        )

    def _load_preferences(self) -> None:
        """Load user preferences from QSettings.

        Follows whitelist design: persisted "Always Allow" choices are
        cleared on startup. Users must re-approve tools each session
        for security. Only the base auto-approved set (read-only Qt
        introspection tools) persists across sessions.
        """
        # Clear any previously persisted always-allowed tools.
        # This ensures a clean slate each session (whitelist design).
        settings = QSettings("ncs", "pyside-claude")
        settings.remove("permission/user_always_allowed")


# Backend-specific glue lives with the Claude backend; re-exported for callers.
from lightfall.agents.backends.claude_code.permissions import (  # noqa: E402
    create_can_use_tool_callback,
    create_pre_tool_use_hook,
)

__all__ = ["PermissionManager", "create_can_use_tool_callback", "create_pre_tool_use_hook"]
