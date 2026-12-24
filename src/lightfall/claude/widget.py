"""ClaudeAssistantWidget - High-level embeddable chat widget."""

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import qtawesome as qta
import shiboken6
from PySide6.QtCore import QSize, QStringListModel, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QKeyEvent, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCompleter,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from lightfall.agents.attachments import AttachmentError, compose, display_parts
from lightfall.agents.backend import TranscriptEntry
from lightfall.claude.agent import QtClaudeAgent
from lightfall.claude.bus_endpoint import BusCardEntry, BusCardModel, ClaudeSessionEndpoint
from lightfall.claude.voice_queue import VoiceQueue, VoiceQueueStrip
from lightfall.claude.widgets import attachments as attach
from lightfall.claude.widgets.permission_request import PermissionRequestWidget
from lightfall.claude.widgets.question_request import QuestionRequestWidget
from lightfall.claude.widgets.task_card import TaskCard
from lightfall.claude.widgets.work_proposal import WorkProposalWidget
from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider
from lightfall.ui.theme import scaled_pt
from lightfall.utils.crash_diagnostics import gui_thread_only, safe_call
from lightfall.utils.logging import logger


def _resolve_backend_info(agent=None):
    """The descriptor for ``agent``'s backend (or the selected one, before the agent
    exists); Claude Code's if the lookup fails."""
    from lightfall.agents.backends import info
    from lightfall.agents.backends.select import AGY, CLAUDE_CODE

    try:
        if agent is not None:
            # Match the backend the agent actually built, not a fresh pref read.
            return info.backend_info(AGY if agent._agy else CLAUDE_CODE)
        return info.backend_info()
    except Exception as exc:  # noqa: BLE001 - naming/menus must never break the widget
        logger.warning("Assistant: backend lookup failed ({}); using Claude Code's", exc)
        return info.ClaudeCodeInfo()


@dataclass
class _StreamingBubble:
    """Tracks one in-progress streamed assistant block."""
    kind: str  # "text" or "thinking"
    frame: QWidget
    label: QLabel
    buffer: str = ""


class HeightForWidthWidget(QWidget):
    """Container widget that correctly reports minimumSizeHint for word-wrapped content.

    QScrollArea with widgetResizable=True uses layout.minimumSize() which
    calculates height at the widget's preferred width, not its actual width.
    This causes inflated height when word-wrapped QLabels are present.
    """

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        if self.layout():
            return self.layout().heightForWidth(width)
        return super().heightForWidth(width)

    def minimumSizeHint(self):
        base = super().minimumSizeHint()
        if self.layout() and self.width() > 0:
            h = self.layout().minimumHeightForWidth(self.width())
            return QSize(base.width(), h)
        return base


class _ChatInput(QPlainTextEdit):
    """Multi-line chat input.

    Enter submits the query (emits ``submit_requested``); Shift+Enter inserts a
    newline. The field starts at one line and auto-grows with content up to
    ``_MAX_LINES``, after which it scrolls.
    """

    submit_requested = Signal()
    queue_requested = Signal()  # Ctrl+Enter: hold the message until the turn ends
    files_dropped = Signal(list)  # local file paths dropped or pasted
    image_pasted = Signal(object)  # QImage pasted or dropped

    _MAX_LINES = 6
    _MENTION = re.compile(r"@([\w.:-]*)$")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("Message")
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Scrollbar is toggled in _adjust_height: hidden while the field
        # auto-grows, shown only once content exceeds _MAX_LINES.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setTabChangesFocus(True)
        self.document().documentLayout().documentSizeChanged.connect(
            self._adjust_height
        )
        self._adjust_height()
        # "@" completes names from a source the owner sets (the device catalog).
        self._mention_source = None
        self._completer = QCompleter(self)
        self._completer.setModel(QStringListModel(self._completer))
        self._completer.setWidget(self)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.activated[str].connect(self._insert_mention)

    def set_mention_source(self, source) -> None:
        """*source*: a callable returning the names "@" completes."""
        self._mention_source = source

    def _mention_prefix(self) -> str | None:
        cursor = self.textCursor()
        before = cursor.block().text()[: cursor.positionInBlock()]
        match = self._MENTION.search(before)
        if match is None or (match.start() > 0 and not before[match.start() - 1].isspace()):
            return None
        return match.group(1)

    def _update_mention_popup(self) -> None:
        prefix = self._mention_prefix()
        popup = self._completer.popup()
        if prefix is None or self._mention_source is None:
            popup.hide()
            return
        if not popup.isVisible():  # opening: refresh the names once per mention
            self._completer.model().setStringList(list(self._mention_source()))
        self._completer.setCompletionPrefix(prefix)
        if self._completer.completionCount() == 0:
            popup.hide()
            return
        popup.setCurrentIndex(self._completer.completionModel().index(0, 0))
        rect = self.cursorRect()
        rect.setWidth(max(220, popup.sizeHintForColumn(0) + 24))
        self._completer.complete(rect)

    def _insert_mention(self, name: str) -> None:
        prefix = self._mention_prefix()
        if prefix is None:
            return
        cursor = self.textCursor()
        cursor.movePosition(cursor.MoveOperation.Left, cursor.MoveMode.KeepAnchor, len(prefix))
        cursor.insertText(f"{name} ")
        self.setTextCursor(cursor)

    def canInsertFromMimeData(self, source) -> bool:
        return source.hasImage() or source.hasUrls() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source) -> None:
        """Paste or drop: files and images become attachments, text stays text."""
        paths = [u.toLocalFile() for u in source.urls() if u.isLocalFile()] \
            if source.hasUrls() else []
        if paths:
            self.files_dropped.emit(paths)
        elif source.hasImage():
            self.image_pasted.emit(source.imageData())
        else:
            super().insertFromMimeData(source)

    def showEvent(self, event) -> None:
        # Recompute once the stylesheet/frame are applied: contentsMargins (and
        # thus the frame overhead) are zero until the widget is polished, so the
        # __init__ call alone would leave the field one chrome-height too short
        # and jump on the first keystroke.
        super().showEvent(event)
        self._adjust_height()

    def _line_height(self) -> int:
        return int(self.fontMetrics().lineSpacing())

    def _viewport_content_height(self, lines: int) -> int:
        # The text lines plus the document margin Qt reserves inside the viewport.
        # The trailing +1 matches QPlainTextEdit's scroll-range math, which
        # treats the visible height as ``viewport - margin - 1``. Without it
        # the last line looks 1px clipped, Qt allows scrolling by one line,
        # and the field can scroll its only line out of view (text typed but
        # invisible).
        return (
            lines * self._line_height()
            + 2 * int(self.document().documentMargin())
            + 1
        )

    def _frame_overhead(self) -> int:
        # Space the frame/border/padding occupy *outside* the scroll viewport.
        # Measured directly so it works whether the border comes from the native
        # frame or from a Qt Style Sheet (which lands in contentsMargins).
        overhead = self.height() - self.viewport().height()
        if overhead > 0:
            return overhead
        margins = self.contentsMargins()
        return margins.top() + margins.bottom() + self.frameWidth() * 2

    def _adjust_height(self) -> None:
        # QPlainTextDocumentLayout reports document height in *lines* (qreal),
        # not pixels.
        doc_lines = self.document().size().height()
        lines = max(1, min(self._MAX_LINES, math.ceil(doc_lines)))
        self.setFixedHeight(
            self._viewport_content_height(lines) + self._frame_overhead()
        )
        # Only allow scrolling once content exceeds the cap.
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if doc_lines > self._MAX_LINES
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        if doc_lines <= self._MAX_LINES:
            # Everything fits: make sure no stale scroll offset hides content.
            self.verticalScrollBar().setValue(0)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._completer.popup().isVisible() and event.key() in (
                Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab, Qt.Key.Key_Escape):
            event.ignore()  # the completer takes these while its list is open
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                # Shift+Enter: insert a newline.
                super().keyPressEvent(event)
            elif event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.queue_requested.emit()
            else:
                self.submit_requested.emit()
            return
        super().keyPressEvent(event)
        self._update_mention_popup()  # only typing opens the "@" list


class ClaudeAssistantWidget(QWidget):
    """
    A widget that provides a chat interface with Claude.

    This widget embeds a complete chat UI where users can interact with Claude
    about the target Qt window. Claude can see, understand, and interact with
    the target window's widgets.

    Example:
        ```python
        from PySide6.QtWidgets import QApplication, QMainWindow
        from lightfall.claude import ClaudeAssistantWidget

        app = QApplication([])
        window = QMainWindow()

        # Create Claude assistant for the window
        claude = ClaudeAssistantWidget(target_window=window)
        claude.show()

        window.show()
        app.exec()
        ```

    Signals:
        approval_needed(str, str, dict): Emitted when a tool needs user approval.
            Arguments: (request_id, tool_name, tool_input)
        approval_resolved(str, bool): Emitted when user resolves an approval request.
            Arguments: (request_id, was_allowed)
    """

    # Signals
    query_started = Signal()                     # Emitted when a query begins processing
    approval_needed = Signal(str, str, dict)   # request_id, tool_name, tool_input
    approval_resolved = Signal(str, bool)       # request_id, was_allowed
    model_change_requested = Signal(str)   # combo preset the user picked
    effort_change_requested = Signal(str)  # effort level the user picked

    # Set by the hosting session tab when its picks differ from the global
    # preference (secondary tabs); None = the menu ticks the preference.
    model_override: str | None = None
    effort_override: str | None = None
    bus_pending_changed = Signal(int)      # pending agent-message card count
    cards_changed = Signal(int)            # open approval/work/question cards
    card_opened = Signal(str)              # "approval" or "question"

    # Snapshotted in __init__ (class defaults cover widgets built without it).
    _backend_info = None
    _speaker: str | None = None
    _sign_in_hint: QFrame | None = None
    _auth_future = None
    _auth_generation = 0
    # Built in __init__; None only for widgets assembled without it (tests).
    voice_queue: VoiceQueue | None = None
    #: "Stop after this step" was pressed and the turn has not ended yet.
    _soft_stop_requested = False
    _turn_errored = False

    @property
    def backend_info(self):
        """The ``BackendInfo`` this widget's agent was built with.

        Fixed for the widget's lifetime: a backend switch saved while a reply
        runs only takes effect when the panel rebuilds the widget, so until then
        the tune menu, toasts and names keep describing the live agent.
        """
        if self._backend_info is None:
            self._backend_info = _resolve_backend_info()
        return self._backend_info

    @property
    def speaker_name(self) -> str:
        """The backend's display name ("Claude", "Gemini")."""
        if self._speaker is None:
            self._speaker = self.backend_info.display_name
        return self._speaker

    def __init__(
        self,
        target_window: QWidget,
        api_key: str | None = None,
        api_url: str | None = None,
        cli_path: str | None = None,
        additional_system_prompt: str | None = None,
        permission_mode: str = "default",
        require_approval: bool = True,
        model: str | None = None,
        effort: str | None = None,
        max_turns: int | None = None,
        backend: str | None = None,
        resume: str | None = None,
        disable_betas: bool = False,
        spec=None,
        launched_by: str | None = None,
        parent: QWidget | None = None
    ):
        """
        Initialize the Claude assistant widget.

        Args:
            target_window: The Qt window for Claude to interact with
            api_key: Anthropic API key. Optional if authenticated via `claude login`.
                    Can also be set via ANTHROPIC_API_KEY environment variable.
            api_url: Not used - set ANTHROPIC_BASE_URL environment variable instead
            cli_path: Path to Claude Code CLI executable (auto-detected if not provided)
            additional_system_prompt: Optional additional text to append to the system prompt.
            permission_mode: SDK permission mode ('default', 'acceptEdits', 'bypassPermissions').
            require_approval: If True, show UI approval for tool calls (default True).
                              Set False alongside permission_mode='bypassPermissions' to
                              fully silence prompts.
            launched_by: Bus name of the agent that launched this session via
                         ``mcp__bus__launch_agent``, if any. Seeds the new
                         session's bus endpoint with an auto-accept whitelist
                         for this sender.
            parent: Parent widget

        Note:
            Authentication can be provided in two ways:
            1. API Key: Pass api_key or set ANTHROPIC_API_KEY environment variable
            2. OAuth (subscription): Run `claude login` in terminal to authenticate with your
               Claude Pro/Max subscription. No API key needed after login.
        """
        super().__init__(parent)

        self.target_window = target_window
        self._require_approval = require_approval
        # Read the backend once, with the agent below: see ``backend_info``.
        self._backend_info = _resolve_backend_info()

        # Track pending permission widgets by request_id
        self._pending_permission_widgets: dict[str, PermissionRequestWidget] = {}
        # request_id -> QuestionRequestWidget
        self._pending_question_widgets: dict[str, QuestionRequestWidget] = {}
        # Work proposal cards waiting for an answer (or, once approved, for their
        # grant), and the card of the approval in force (docked until it ends).
        self._work_cards: dict[str, WorkProposalWidget] = {}
        self._active_work_card: WorkProposalWidget | None = None
        # block_id -> _StreamingBubble for in-progress streamed text/thinking.
        self._streaming_bubbles: dict[str, _StreamingBubble] = {}
        # task_id -> TaskCard
        self._task_cards: dict[str, TaskCard] = {}
        # tool_use_id -> task_id (so the Task tool's tool_called / tool_result
        # can be suppressed in favor of the card)
        self._task_tool_use_ids: dict[str, str] = {}
        # Track tool names for "Always Allow" functionality
        self._pending_tool_names: dict[str, str] = {}
        # Thinking / tool-usage fragments, hidden by default; the panel's
        # title-bar toggle flips visibility via set_verbose_visible().
        self._verbose_visible = False
        self._verbose_widgets: list[QWidget] = []

        # Create the agent
        try:
            # ``spec`` selects which agent definition this session runs. The
            # tabbed panel passes one per tab; callers that don't (legacy /
            # tests) get the main "lightfall" agent as before.
            if spec is None:
                from lightfall.agents.registry import AgentSpecRegistry

                spec = AgentSpecRegistry.get_instance().get("lightfall")

            self.agent = QtClaudeAgent(
                target_window,
                api_key,
                api_url,
                cli_path,
                permission_mode=permission_mode,
                max_turns=max_turns or ClaudeSettingsProvider.get_max_turns(),
                additional_system_prompt=additional_system_prompt,
                require_approval=require_approval,
                model=model,
                effort=effort,
                resume=resume,
                disable_betas=disable_betas,
                spec=spec,
                parent=self,
                backend=backend,
            )
        except ValueError as e:
            # API key not provided
            self._setup_error_ui(str(e))
            return
        self._backend_info = _resolve_backend_info(self.agent)

        # Bus-message cards: pure-logic bookkeeping (see BusCardModel), plus
        # a card-entry -> live QFrame map so signal handlers can update or
        # remove the right widget.
        self._bus_card_model = BusCardModel()
        self._bus_card_widgets: dict[int, QFrame] = {}

        # Bus endpoint: routes messages from other agents into this session
        # per the spec's delivery policy (default "queue" if no spec).
        self.bus_endpoint = ClaudeSessionEndpoint(
            name=spec.name if spec else "lightfall",
            description=spec.description if spec else "Lightfall assistant",
            submit=self._submit_bus_prompt,
            is_busy=lambda: self.agent.is_busy() or self._is_busy,
            on_queued=lambda sender, message: None,
            policy=spec.on_message if spec else "queue",
            auto_accept_senders={launched_by} if launched_by else None,
            parent=self,
        )
        self.bus_endpoint.message_queued.connect(self._on_bus_message_queued)
        self.bus_endpoint.message_auto_accepted.connect(
            self._on_bus_message_auto_accepted
        )

        # Prompts submitted (by voice) while the agent was busy; see
        # submit_user_prompt. Drains before AgentBus pending messages.
        self.voice_queue = VoiceQueue(self)
        # True once error_occurred fires during the current turn.
        self._turn_errored = False

        # Setup UI
        self._setup_ui()
        self._connect_signals()
        self.agent.query_completed.connect(self._flush_bus_on_completion)
        # A finished turn proves the backend is signed in.
        self.agent.query_completed.connect(self._on_turn_completed_sign_in)
        self._check_sign_in()

    def _setup_ui(self) -> None:
        """Setup the user interface."""
        self.setWindowTitle("Assistant")
        self.setMinimumSize(400, 100)

        # Main layout
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # Permission request container (appears above conversation)
        self._permission_container = QWidget()
        self._permission_layout = QVBoxLayout(self._permission_container)
        self._permission_layout.setContentsMargins(0, 0, 0, 0)
        self._permission_layout.setSpacing(8)
        self._permission_container.hide()  # Hidden when no pending requests
        layout.addWidget(self._permission_container)

        # Chat display — scroll area with vertical widget layout
        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        self._chat_container = HeightForWidthWidget()
        self._chat_layout = QVBoxLayout(self._chat_container)
        self._chat_layout.setContentsMargins(0, 0, 0, 0)
        self._chat_layout.setSpacing(4)
        self._chat_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._scroll_area.setWidget(self._chat_container)
        layout.addWidget(self._scroll_area)

        # Autoscroll: track whether user is at bottom before content changes
        self._at_bottom = True
        sb = self._scroll_area.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll_value_changed)
        sb.rangeChanged.connect(self._on_scroll_range_changed)

        # Voice queue strip: prompts waiting for the agent, just above the input row.
        self._voice_queue_strip = VoiceQueueStrip(self.voice_queue)
        self._voice_queue_strip.send_queued_requested.connect(self._on_send_queued)
        layout.addWidget(self._voice_queue_strip)

        # What goes with the next message (screenshots, files, devices).
        self._attachments = attach.AttachmentChips()
        layout.addWidget(self._attachments)

        # Input area
        input_layout = QHBoxLayout()
        self._input_layout = input_layout
        input_layout.setAlignment(Qt.AlignmentFlag.AlignBottom)

        from PySide6.QtWidgets import QMenu, QToolButton

        input_layout.setSpacing(3)  # as in the icon sidebar
        self._row_buttons: list[QToolButton] = []

        def flat_button(icon: str, tooltip: str, name: str = "") -> QToolButton:
            """Flat icon-only button, sized and spaced like the icon sidebar's."""
            button = QToolButton()
            button.setIcon(qta.icon(icon))
            button.setAutoRaise(True)
            button.setToolTip(tooltip)
            button.setAccessibleName(name or tooltip)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._row_buttons.append(button)
            return button

        def menu_button(button: QToolButton, build) -> QMenu:
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            # No drop-down arrow: it would widen the square (tooltip says it's a menu).
            button.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")
            menu = QMenu(button)
            menu.aboutToShow.connect(build)
            button.setMenu(menu)
            return menu

        self.add_button = flat_button(
            "mdi6.plus",
            "Add a screenshot, a file or a device to your message.\n"
            "You can also drop or paste files and images, and type @ for a device.",
            name="Add to message")
        self._add_menu = menu_button(self.add_button, self._build_add_menu)
        input_layout.addWidget(self.add_button)

        self.input_field = _ChatInput()
        self.input_field.files_dropped.connect(self._attach_paths)
        self.input_field.image_pasted.connect(self._attach_pasted_image)
        self.input_field.set_mention_source(lambda: [d.name for d in attach.catalog_devices()])
        self.input_field.setPlaceholderText(
            f"Hi {self.speaker_name}, Tell me about Lightfall...  (Shift+Enter for a new line)"
        )
        self.input_field.submit_requested.connect(self._send_query)
        self.input_field.queue_requested.connect(self._queue_query)
        input_layout.addWidget(self.input_field)

        self.send_button = flat_button("mdi6.send", "Send your message", name="Send")
        self.send_button.clicked.connect(self._on_send_button_clicked)
        input_layout.addWidget(self.send_button)

        # Other ways to stop, next to Cancel; shown only while a turn runs.
        self.stop_menu_button = flat_button(
            "mdi6.debug-step-over", "Stop after this step, or stop now and abort the plan",
            name="More ways to stop")
        self._stop_menu = menu_button(self.stop_menu_button, self._build_stop_menu)
        self._stop_menu.setToolTipsVisible(True)
        self.stop_menu_button.hide()
        # Left of Send/Cancel, so accessories keep their place right after it.
        input_layout.insertWidget(input_layout.indexOf(self.send_button), self.stop_menu_button)

        self.tune_button = flat_button("mdi6.tune-variant", "Model / reasoning effort")
        self._tune_menu = menu_button(self.tune_button, self._build_tune_menu)
        input_layout.addWidget(self.tune_button)

        # Compact: summarize the conversation to free up context. Hidden until
        # a context reading arrives from a backend that can compact.
        self.compact_button = flat_button(
            "mdi6.arrow-collapse-vertical",
            "Compact conversation: replace it with a summary to free up context.\n"
            "The assistant keeps the gist but loses the detail of earlier steps.",
            name="Compact conversation")
        self.compact_button.clicked.connect(self._compact)
        self.compact_button.hide()
        input_layout.addWidget(self.compact_button)

        self.reset_button = flat_button("mdi6.broom", "Reset conversation")
        self.reset_button.clicked.connect(self._on_reset_conversation)
        input_layout.addWidget(self.reset_button)

        self._size_row_buttons()
        from lightfall.ui.theme import ThemeManager

        # Font-size changes emit theme_changed; button sizes are in pixels.
        ThemeManager.get_instance().theme_changed.connect(self._size_row_buttons)

        layout.addLayout(input_layout)

        self._context_reading = None  # latest ContextReading
        self._context_warned = False  # the high-use notice was shown for this fill-up
        self._compact_note: QLabel | None = None  # "Compacting..." line awaiting its result
        self._compacted: tuple | None = None  # (note, text, tokens before) awaiting a reading

        # Track busy state for button toggling
        self._is_busy = False
        self._accepting_input = True
        self._soft_stop_pausing = False
        self._pause_watch = QTimer(self)
        self._pause_watch.setInterval(500)
        self._pause_watch.timeout.connect(self._check_pause_reached)
        # Store default placeholder for restoration
        self._default_placeholder = (
            f"Hi {self.speaker_name}, Tell me about Lightfall...  (Shift+Enter for a new line)"
        )
        # placeholder_flash bookkeeping: (flashed text, placeholder to restore).
        self._flash: tuple[str, str] | None = None
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._end_placeholder_flash)

    def _size_row_buttons(self, *_args: object) -> None:
        """Size the input row's buttons like the icon sidebar's, at the current font."""
        from PySide6.QtCore import QSize

        from lightfall.ui.docking.icon_sidebar import IconStripButton
        from lightfall.ui.theme import ThemeManager

        scale = ThemeManager.get_instance().scale_px
        icon, box = scale(IconStripButton.BASE_ICON_PX), scale(IconStripButton.BASE_BOX_PX)
        for button in self._row_buttons:
            button.setIconSize(QSize(icon, icon))
            button.setFixedSize(box, box)

    def add_input_accessory(self, widget: QWidget) -> None:
        """Insert ``widget`` into the input row, immediately after the Send button."""
        index = self._input_layout.indexOf(self.send_button)
        self._input_layout.insertWidget(index + 1, widget)

    def set_voice_queue(self, queue: VoiceQueue) -> None:
        """Adopt ``queue`` (e.g. handed across a widget rebuild) and show it in the strip."""
        old = self.voice_queue
        if old is queue:
            return
        # Take Qt ownership: the queue was parented to the widget that built it,
        # and that widget's deletion would otherwise delete the queue with it.
        queue.setParent(self)
        self.voice_queue = queue
        self._voice_queue_strip.set_queue(queue)  # also disconnects the old queue
        if old is not None and shiboken6.isValid(old) and old.parent() is self:
            old.deleteLater()

    def placeholder_flash(self, text: str, ms: int = 1500) -> None:
        """Show ``text`` as the input placeholder for ``ms`` milliseconds.

        On expiry the previous placeholder comes back, unless something else
        (e.g. a busy-state change) replaced the flashed text meanwhile.
        """
        current = self.input_field.placeholderText()
        # Chain onto a running flash only while it is still showing; if something
        # (e.g. _set_busy_state) replaced it, the current placeholder is the one
        # to come back to.
        if self._flash is not None and current == self._flash[0]:
            restore = self._flash[1]
        else:
            restore = current
        self._flash = (text, restore)
        self.input_field.setPlaceholderText(text)
        self._flash_timer.start(max(0, int(ms)))

    def _end_placeholder_flash(self) -> None:
        if self._flash is None:
            return
        text, restore = self._flash
        self._flash = None
        if self.input_field.placeholderText() == text:
            self.input_field.setPlaceholderText(restore)

    def _setup_error_ui(self, error_message: str) -> None:
        """Setup error UI when initialization fails."""
        layout = QVBoxLayout(self)
        error_label = QLabel(f"Error: {error_message}")
        error_label.setWordWrap(True)
        error_label.setStyleSheet("color: red; padding: 20px;")
        layout.addWidget(error_label)

    def _connect_signals(self) -> None:
        """Connect agent signals to UI updates."""
        self.agent.message_received.connect(self._on_message)
        self.agent.thinking_received.connect(self._on_thinking)
        self.agent.tool_called.connect(self._on_tool_called)
        self.agent.tool_result.connect(self._on_tool_result)
        self.agent.error_occurred.connect(self._on_error)
        self.agent.query_completed.connect(self._on_query_completed)
        self.agent.query_cancelled.connect(self._on_query_cancelled)
        self.agent.turn_started.connect(self._on_turn_started)

        # AskUserQuestion is interactive, not a permission gate — always
        # connect, regardless of approval mode. In bypassPermissions the
        # user still wants to see clarifying questions; the agent.py
        # mirror of this asymmetry must be kept in sync with this.
        self.agent.question_requested.connect(self._on_question_requested)
        # Expiry withdraws question cards too, so it is connected in every mode;
        # ids without a card (permission requests in bypass mode) are ignored.
        self.agent.permission_expired.connect(self._on_permission_expired)

        # Standard permission approval signals only when approvals required.
        if self._require_approval:
            self.agent.permission_requested.connect(self._on_permission_requested)
            # Work proposals (plan-then-approve); absent on older or fake agents.
            for name, slot in (("work_approval_requested", self._on_work_approval_requested),
                               ("grant_changed", self._on_grant_changed)):
                signal = getattr(self.agent, name, None)
                if signal is not None:
                    signal.connect(slot)

        # Partial streaming
        self.agent.partial_block_started.connect(self._on_partial_block_started)
        self.agent.partial_text.connect(self._on_partial_text)
        self.agent.partial_thinking.connect(self._on_partial_thinking)
        self.agent.partial_block_finished.connect(self._on_partial_block_finished)

        # Context meter; absent on older or fake agents.
        for name, slot in (("context_usage", self._on_context_usage),
                           ("compacted", self._on_compacted),
                           ("cockpit_reset", self._reset_context_state)):
            signal = getattr(self.agent, name, None)
            if signal is not None:
                signal.connect(slot)

        # Task tool subagent progress
        self.agent.task_started.connect(self._on_task_started)
        self.agent.task_progress.connect(self._on_task_progress)
        self.agent.task_finished.connect(self._on_task_finished)

    @Slot()
    def _on_send_button_clicked(self) -> None:
        """Handle send/cancel button click."""
        if self._is_busy:
            # Cancel the current query
            self._cancel_query()
        else:
            # Send a new query
            self._send_query()

    @Slot()
    def _send_query(self) -> None:
        """Send the text typed in the input field.

        While a turn is running the message steers it: the agent takes it in at
        its next step. A backend that cannot do that gets it after the turn.
        """
        prompt = self._take_prompt()

        if not prompt:
            return

        if self._is_busy or self.agent.is_busy():
            if self._can_steer():
                self._send_steering(prompt)
            else:
                self._queue_prompt(prompt)
                self.placeholder_flash(
                    f"Queued: {self.speaker_name} gets it when this turn ends", 2500
                )
            return

        self._send_prompt(prompt)

    def send_message(self, text: str) -> Literal["sent", "steered", "queued", "ignored"]:
        """Send ``text`` from code as if the user had typed it and pressed Enter.

        The input field and staged attachments are left alone: an unsent draft
        stays where it is and nothing the user staged is swept in. Idle: a turn
        starts. Busy: the text steers the running turn where the backend allows
        it, otherwise it waits in the queue until the turn ends.
        """
        text = text.strip()
        if not text:
            return "ignored"
        if self._is_busy or self.agent.is_busy():
            if self._can_steer():
                self._send_steering(text)
                return "steered"
            self._queue_prompt(text)
            return "queued"
        self._send_prompt(text)
        return "sent"

    @Slot()
    def _queue_query(self) -> None:
        """Ctrl+Enter: hold the typed text until the running turn ends."""
        if not (self._is_busy or self.agent.is_busy()):
            self._send_query()
            return
        prompt = self._take_prompt()
        if not prompt:
            return
        self._queue_prompt(prompt)

    def _take_prompt(self) -> str:
        """The typed text with its attachments, clearing both; "" if there is nothing.

        A device named with "@" comes along as an attachment too.
        """
        text = self.input_field.toPlainText().strip()
        items = self._attachments.items()
        if not text and not items:
            return ""
        mentioned = set(re.findall(r"(?<!\S)@([\w.:-]+)", text))
        if mentioned:
            have = {a.label for a in items if a.kind == "device"}
            for device in attach.catalog_devices():
                if device.name in mentioned and device.name not in have \
                        and len(items) < attach.MAX_ATTACHMENTS:
                    items.append(attach.device_attachment(device))
        self.input_field.clear()
        self._attachments.clear()
        return compose(text, items)

    # --- Adding things to the message ---

    def _build_add_menu(self) -> None:
        menu = self._add_menu
        menu.clear()
        window = self.target_window
        if window is not None:
            menu.addAction(qta.icon("mdi6.monitor-screenshot"), "Screenshot of the window",
                           lambda: self._attach_widget(window, "Window screenshot"))
            panels = self._visible_panels()
            if panels:
                sub = menu.addMenu(qta.icon("mdi6.dock-window"), "Screenshot of a panel")
                self._add_submenu = sub  # keep the wrapper: Qt deletes the menu with it
                for title, panel in panels:
                    sub.addAction(title, lambda p=panel, t=title: self._attach_widget(p, t))
        menu.addAction(qta.icon("mdi6.paperclip"), "Image or file…", self._attach_files)
        menu.addAction(qta.icon("mdi6.chip"), "Device…", self._attach_device)
        menu.addAction(qta.icon("mdi6.chart-line"), "Run…", self._attach_run)

    def _visible_panels(self) -> list[tuple[str, QWidget]]:
        """(title, widget) of each panel showing in the target window."""
        window = self.target_window
        ids = getattr(window, "list_open_panels", None)
        get = getattr(window, "get_panel", None)
        if not callable(ids) or not callable(get):
            return []
        out = []
        try:
            for panel_id in ids():
                panel = get(panel_id)
                if panel is not None and shiboken6.isValid(panel) and panel.isVisible():
                    out.append((panel.windowTitle() or str(panel_id), panel))
        except Exception as e:  # noqa: BLE001 - a menu must still open
            logger.debug("Assistant: could not list panels for screenshots: {}", e)
        return sorted(out, key=lambda item: item[0].lower())

    def _add_attachment(self, make) -> None:
        """Run *make* and add what it returns; say why in the input if it cannot."""
        try:
            attachment = make()
        except AttachmentError as e:
            self.placeholder_flash(str(e), 4000)
            return
        if not self._attachments.add(attachment) \
                and len(self._attachments.items()) >= attach.MAX_ATTACHMENTS:
            self.placeholder_flash(
                f"A message takes at most {attach.MAX_ATTACHMENTS} attachments", 3000)
        self.input_field.setFocus()

    def _attach_widget(self, widget: QWidget, label: str) -> None:
        self._add_attachment(lambda: attach.widget_attachment(widget, label))

    def _attach_files(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        paths, _ = QFileDialog.getOpenFileNames(self, "Add images or files to your message")
        self._attach_paths(paths)

    @Slot(list)
    def _attach_paths(self, paths: list) -> None:
        for path in paths:
            self._add_attachment(lambda p=path: attach.path_attachment(p))

    @Slot(object)
    def _attach_pasted_image(self, image) -> None:
        self._add_attachment(lambda: attach.image_attachment(image))

    def _attach_device(self) -> None:
        devices = attach.catalog_devices()
        if not devices:
            self.placeholder_flash("No devices in the catalog yet", 3000)
            return
        picker = attach.DevicePicker(devices, self)
        if picker.exec() and picker.selected() is not None:
            device = picker.selected()
            self._add_attachment(lambda: attach.device_attachment(device))

    def _attach_run(self) -> None:
        """Pick a recent run; the catalog is read off the GUI thread."""
        from lightfall.utils.threads import QThreadFuture

        picker = attach.RunPicker(self)

        def loaded(runs) -> None:
            if shiboken6.isValid(picker):
                picker.set_runs(runs)

        def failed(exc) -> None:
            if shiboken6.isValid(picker):
                picker.set_error(str(exc) if isinstance(exc, AttachmentError)
                                 else f"The data catalog could not be read: {exc}")

        self._runs_future = QThreadFuture(
            attach.fetch_recent_runs, callback_slot=loaded, except_slot=failed,
            name="assistant-recent-runs", log_exceptions=False,
        )
        self._runs_future.start()
        if picker.exec() and picker.selected() is not None:
            run = picker.selected()
            self._add_attachment(lambda: attach.run_attachment(run))

    def _can_steer(self) -> bool:
        """The backend takes a message into the turn that is running."""
        can = getattr(self.agent, "can_steer", None)
        return bool(can()) if callable(can) else False

    def _send_steering(self, prompt: str) -> None:
        """Send ``prompt`` into the running turn and show it in the chat."""
        self._append_user_message(prompt, label="You · steering")
        logger.debug("Assistant: steering message sent mid-turn")
        self.agent.query_sync(prompt)

    def _queue_prompt(self, prompt: str) -> None:
        """Hold ``prompt`` in the queue strip; it goes when the session is idle."""
        if self.voice_queue is None:  # no queue to hold it: send it now
            self._send_steering(prompt)
            return
        self.voice_queue.push(prompt)

    def _send_prompt(self, prompt: str) -> None:
        """Show ``prompt`` as a user message and start a turn with it."""
        # Show user message
        self._append_user_message(prompt)
        self._turn_errored = False

        # Set busy state - disable input and change button to Cancel
        self._set_busy_state(True, f"{self.speaker_name} is thinking...")
        self.query_started.emit()

        # Send to Claude (non-blocking)
        self.agent.query_sync(prompt)

    def _cancel_query(self) -> None:
        """Cancel the current query."""
        if self.agent.cancel():
            self._set_busy_state(True, "Cancelling...", accept_input=False)
            self.send_button.setEnabled(False)  # Disable while cancelling
        else:
            self._append_system_message("No query to cancel")

    # --- Context reading / compact ---

    @Slot(dict)
    def _on_context_usage(self, info: dict) -> None:
        """Keep the latest context-window reading; warn once when it runs high.

        The percentage itself is shown by the panel's title-bar cockpit."""
        from lightfall.claude.cockpit import CONTEXT_WARN_PCT, ContextReading, tokens_text

        reading = ContextReading.from_usage(info)
        if reading is None:
            return
        if self._compacted is not None:
            note, text, before = self._compacted
            self._compacted = None
            if before and reading.total is not None:
                safe_call(note, "setText", f"{text} Context went from "
                          f"{tokens_text(before)} to {tokens_text(reading.total)} tokens.")
        self._context_reading = reading
        self.compact_button.setVisible(self._can_compact())
        if reading.level == "high" and not self._context_warned:
            self._context_warned = True
            if self._can_compact():
                self._append_system_message(reading.warning())
        elif reading.pct < CONTEXT_WARN_PCT:
            self._context_warned = False  # compacted or reset: warn again next time

    def _can_compact(self) -> bool:
        return bool(getattr(self.backend_info.caps, "compact", False)) and callable(
            getattr(self.agent, "compact", None))

    @Slot()
    def _compact(self) -> None:
        """Ask the assistant to summarize the conversation so far."""
        if not self._can_compact():
            return
        if not self._can_send_now() or self.agent.is_busy():
            self.placeholder_flash("Compact when this turn has finished", 2500)
            return
        self._compact_note = self._append_system_message("Compacting the conversation…")
        self._turn_errored = False
        self._set_busy_state(True, "Compacting the conversation...")
        self.query_started.emit()
        if not self.agent.compact():
            self._compact_note.setText("Could not compact the conversation right now")
            self._compact_note = None
            self._set_busy_state(False)

    @Slot(dict)
    def _on_compacted(self, info: dict) -> None:
        """The backend summarized the conversation (asked for, or on its own)."""
        note, self._compact_note = self._compact_note, None
        if info.get("trigger") == "manual":
            text = "Conversation compacted."
            if note is not None:
                safe_call(note, "setText", text)
            else:
                note = self._append_system_message(text)
        else:
            text = ("The conversation filled the assistant's context and was summarized "
                    "automatically. It may have lost detail from earlier steps.")
            note = self._append_system_message(text)
        # The next reading says what it saved; the backend's own figures leave
        # out the fixed part of the context (instructions, tools).
        before = self._context_reading.total if self._context_reading else None
        self._compacted = (note, text, before)

    @Slot()
    def _reset_context_state(self) -> None:
        self._context_reading = None
        self._context_warned = False
        self._compact_note = None
        self._compacted = None
        self.compact_button.hide()

    # --- Stop after this step / stop now ---

    @staticmethod
    def _engine():
        """The acquisition engine if one exists (never creates one)."""
        try:
            from lightfall.acquire.engine import peek_engine

            return peek_engine()
        except Exception:  # noqa: BLE001 - no engine is a normal state
            return None

    def _engine_state_name(self) -> str:
        engine = self._engine()
        try:
            return engine.state_name.upper() if engine is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def _build_stop_menu(self) -> None:
        menu = self._stop_menu
        menu.clear()
        soft = menu.addAction(qta.icon("mdi6.debug-step-over"), "Stop after this step")
        soft.setToolTip(
            "The action in progress finishes (a running plan pauses at its next "
            "checkpoint); nothing new starts."
        )
        soft.setEnabled(not self._soft_stop_requested)
        soft.triggered.connect(lambda _checked=False: self._stop_after_step())
        plan_active = self._engine_state_name() in ("RUNNING", "PAUSED")
        foreign = plan_active and self._plan_is_operators()
        if foreign:
            soft.setToolTip(
                "The action in progress finishes; nothing new starts. The plan in "
                f"the RunEngine was not started by {self.speaker_name} and keeps running."
            )
        hard = menu.addAction(
            qta.icon("mdi6.stop-circle-outline"),
            "Stop now and abort the plan" if plan_active and not foreign else "Stop now",
        )
        if foreign:
            hard.setToolTip(
                f"Stops {self.speaker_name}. The plan in the RunEngine was not "
                f"started by {self.speaker_name} and keeps running."
            )
            both = menu.addAction(
                qta.icon("mdi6.stop-circle"), "Stop now and abort the running plan")
            both.setToolTip(
                f"Stops {self.speaker_name} and also aborts the plan in the "
                f"RunEngine, which {self.speaker_name} did not start."
            )
            both.triggered.connect(
                lambda _checked=False: self._stop_now(abort_operators_plan=True))
        else:
            hard.setToolTip(
                f"Stops {self.speaker_name} and aborts the plan in the RunEngine."
                if plan_active else f"Stops {self.speaker_name} (no plan is running)."
            )
        hard.triggered.connect(lambda _checked=False: self._stop_now())

    def _plan_is_operators(self) -> bool:
        """The plan in the engine is known to have been started by the operator.

        False when an assistant tool submitted it, and when the engine cannot
        say (then the stop buttons treat it as the assistant's, as before).
        """
        from lightfall.utils.provenance import OPERATOR

        try:
            current = self._engine().get_current_procedure()
        except Exception:  # noqa: BLE001 - no engine, or one without a queue
            return False
        return getattr(current, "submitted_by", "") == OPERATOR

    def _stop_after_step(self) -> None:
        """Soft stop: the current action finishes, then the turn ends.

        Refuses every further tool call this turn (the agent is told why and
        reports), and asks a running plan to pause at its next checkpoint
        (Bluesky's deferred pause), where it can be resumed or aborted. A plan
        the operator started is left running.
        """
        if not self._is_busy or self._soft_stop_requested:
            return
        request = getattr(self.agent, "request_stop_after_step", None)
        enforced = bool(request()) if callable(request) else False
        pausing = False
        engine = self._engine()
        if (engine is not None and self._engine_state_name() == "RUNNING"
                and not self._plan_is_operators()):
            try:
                engine.pause(defer=True)
                pausing = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Assistant: deferred pause failed: {}", exc)
        if not enforced and not pausing:
            self._append_system_message(
                "Stop after this step is not available for this session; use Cancel."
            )
            return
        self._soft_stop_requested = True
        self._soft_stop_pausing = pausing
        self._append_system_message(
            "Stopping after this step: the action in progress finishes and nothing new starts."
            + (" The plan pauses at its next checkpoint." if pausing else "")
        )
        self.input_field.setPlaceholderText("Stopping after this step...")

    def _stop_now(self, abort_operators_plan: bool = False) -> None:
        """Hard stop: abort the plan in the RunEngine and cancel the turn.

        A plan the operator started is aborted only with ``abort_operators_plan``.
        """
        self._end_work_grant("Stop now was pressed")
        engine = self._engine()
        plan_active = (engine is not None
                       and self._engine_state_name() in ("RUNNING", "PAUSED"))
        if plan_active and self._plan_is_operators() and not abort_operators_plan:
            self._append_system_message(
                f"The plan in the RunEngine was not started by {self.speaker_name} "
                "and keeps running."
            )
        elif plan_active:
            try:
                if engine.abort(reason="Stopped from the assistant panel"):
                    self._append_system_message("Plan aborted")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Assistant: plan abort failed: {}", exc)
                self._append_error_message(f"Could not abort the plan: {exc}")
        self._soft_stop_requested = False
        self._soft_stop_pausing = False
        if self._is_busy:
            self._cancel_query()

    def _finish_soft_stop(self) -> None:
        """The turn ended: if the soft stop left a plan paused, offer what next."""
        if not self._soft_stop_requested:
            return
        self._soft_stop_requested = False
        pausing, self._soft_stop_pausing = self._soft_stop_pausing, False
        state = self._engine_state_name()
        if state == "PAUSED":
            self._append_paused_plan_card()
        elif pausing and state == "RUNNING":
            # The pause was asked for but the plan has not reached its
            # checkpoint yet (the last point is still finishing): keep watching.
            self._pause_watch.start()

    def _check_pause_reached(self) -> None:
        state = self._engine_state_name()
        if state == "RUNNING" and not self._is_busy:
            return
        self._pause_watch.stop()
        if state == "PAUSED" and not self._is_busy:
            self._append_paused_plan_card()

    def _append_paused_plan_card(self) -> None:
        colors = self._get_theme_colors()
        card = self._create_card(
            "The plan is paused at a checkpoint. Resume it to carry on from "
            "there, or abort it.",
            accent=colors["system"], label="Plan paused", label_color=colors["system"],
        )
        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 0)
        row.setSpacing(8)
        resume_btn = QPushButton("Resume plan")
        abort_btn = QPushButton("Abort plan")
        row.addWidget(resume_btn)
        row.addWidget(abort_btn)
        row.addStretch(1)
        card.layout().addLayout(row)
        body = self._find_body_label(card)

        def settle(text: str) -> None:
            resume_btn.setEnabled(False)
            abort_btn.setEnabled(False)
            if body is not None:
                body.setText(text)

        def act(resume: bool) -> None:
            engine = self._engine()
            if engine is None or self._engine_state_name() != "PAUSED":
                settle("The plan is no longer paused.")
                return
            try:
                if resume:
                    engine.resume()
                    settle("Plan resumed.")
                else:
                    engine.abort(reason="Aborted from the assistant panel after a pause")
                    settle("Plan aborted.")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Assistant: paused-plan action failed: {}", exc)
                settle(f"That did not work: {exc}")

        resume_btn.clicked.connect(lambda: act(True))
        abort_btn.clicked.connect(lambda: act(False))
        self._add_widget(card)

    def _on_reset_conversation(self) -> None:
        """Reset the conversation — clear chat and start fresh."""
        # Stop any in-progress query
        self.agent.reset_conversation()

        # Clear all chat messages
        while self._chat_layout.count():
            item = self._chat_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        # Clear any pending permission widgets
        for widget in self._pending_permission_widgets.values():
            widget.deleteLater()
        self._pending_permission_widgets.clear()
        self._pending_tool_names.clear()
        # Clear any pending question widgets
        for widget in self._pending_question_widgets.values():
            widget.deleteLater()
        self._pending_question_widgets.clear()
        for card in [*self._work_cards.values(), self._active_work_card]:
            if card is not None:
                card.deleteLater()
        self._work_cards.clear()
        self.cards_changed.emit(0)
        self._active_work_card = None
        # Clear any in-progress streaming bubbles
        self._streaming_bubbles.clear()
        # Verbose fragments were children of the chat layout (deleted above)
        self._verbose_widgets.clear()
        # Clear any task card tracking (the widgets themselves are children
        # of the chat layout and were already deleted above).
        self._task_cards.clear()
        self._task_tool_use_ids.clear()
        self._permission_container.hide()
        # Bus-message cards are children of the chat layout too (already
        # deleted above) -- drop the tracking, then re-render a fresh card
        # for every message still queued in the endpoint. Those messages
        # were never delivered, so they must stay actionable even though
        # the old transcript (and any auto/dismissed historical cards) is
        # gone. Rebuild the model from the endpoint's current pending list
        # so indices line up for later accept(index)/dismiss(index) calls.
        self._bus_card_widgets.clear()
        pending_entries = self._bus_card_model.rebuild_from_pending(
            self.bus_endpoint.pending()
        )
        for entry in pending_entries:
            frame = self._append_bus_message_card(
                entry.sender, entry.message, auto=False, entry=entry
            )
            self._bus_card_widgets[id(entry)] = frame
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

        self._attachments.clear()

        # Reset busy state
        self._set_busy_state(False)

        # Show confirmation
        self._append_system_message("Conversation reset")

    def load_transcript(self, messages: list) -> None:
        """Repaint a restored session's conversation into the chat.

        Resume restores the model's context; the chat itself keeps no history
        model, so we re-render user prompts + assistant text + tool-call chips
        from the SDK SessionMessage list.
        """
        from lightfall.claude.transcript import extract_message_text

        for sm in messages:
            if isinstance(sm, TranscriptEntry):
                role, text, tools = sm.role, sm.text, sm.tool_names
            else:
                role, text, tools = extract_message_text(sm)
            if role == "user":
                if text:
                    self._append_user_message(text)
            elif role == "assistant":
                if text:
                    self._append_assistant_message(text)
                for tool in tools:
                    self._register_verbose_widget(
                        self._append_system_message(
                            f"⚙ {self._format_tool_name(tool)}"
                        )
                    )
        self._append_system_message("— restored session —")

    def _build_tune_menu(self) -> None:
        """Populate the input-row model/effort popup from current settings."""
        from lightfall.agents.backends.info import ModelOption
        menu = self._tune_menu
        menu.clear()
        info = self.backend_info
        current_model = (
            self.model_override if self.model_override is not None
            else info.current_model()
        )
        current_effort = (
            self.effort_override if self.effort_override is not None
            else info.current_effort()
        )

        menu.addSection("Model (live)" if info.caps.live_set_model else "Model (next turn)")
        models = list(info.cached_models())
        if len(models) <= 1:
            self._warm_models(info)  # cold cache: fill it for the next open
        if current_model and all(opt.id != current_model for opt in models):
            # A custom id, or one not (yet) in the cache: show it as chosen.
            models.append(ModelOption(current_model, current_model))
        for opt in models:
            act = menu.addAction(opt.label)
            act.setCheckable(True)
            act.setChecked(opt.id == current_model)
            act.triggered.connect(
                lambda _c=False, v=opt.id: self.model_change_requested.emit(v)
            )
        refresh_act = menu.addAction("↻ Refresh models")
        refresh_act.triggered.connect(self._refresh_models)

        menu.addSection("Effort (next turn)" if info.caps.live_set_effort
                        else "Effort (restarts conversation)")
        # The backend knows which levels the model offers (Claude: xhigh/max
        # are Opus-only; agy: the levels `agy models` lists for the model).
        for level in info.effort_options(current_model):
            act = menu.addAction(level or "Default")
            act.setCheckable(True)
            act.setChecked(level == current_effort)
            act.triggered.connect(
                lambda _c=False, lv=level: self.effort_change_requested.emit(lv)
            )

        menu.addSection("Agent bus")
        auto_respond_act = menu.addAction("Auto-accept agent messages")
        auto_respond_act.setCheckable(True)
        auto_respond_act.setChecked(self.bus_endpoint.policy == "auto")
        auto_respond_act.triggered.connect(self._on_toggle_auto_respond)

    def _on_toggle_auto_respond(self, checked: bool) -> None:
        """Settings-menu toggle: switch the bus endpoint's delivery policy."""
        self.bus_endpoint.set_policy("auto" if checked else "queue")

    def submit_user_prompt(
        self, text: str, *, source: str = "voice"
    ) -> Literal["answered", "sent", "steered", "queued", "ignored"]:
        """Submit ``text`` as a user prompt without touching the input field.

        - ``"ignored"``: ``text`` is blank, or a question card is showing but
          ``text`` gave it nothing usable (e.g. just "and"). An unresolved card
          always consumes the text: it is never also sent or queued, since a
          prompt sent mid-question would reach the agent out of turn.
        - ``"answered"``: a question card is showing; ``text`` answered the current
          question of the oldest one (whether or not that completed the card).
        - ``"sent"``: the session was idle (not cancelling, no permission card,
          nothing queued), so a turn started with ``text``.
        - ``"steered"``: a turn is running and can take a message (see
          ``_can_steer_now``); ``text`` joined it, as a typed Enter would.
        - ``"queued"``: otherwise; it waits in ``voice_queue``.
        """
        text = text.strip()
        if not text:
            return "ignored"
        queue = self.voice_queue
        for card in list(self._pending_question_widgets.values()):
            if card.is_resolved:
                continue
            result = card.answer_text(text)
            return "ignored" if result == "rejected" else "answered"
        if self._can_send_now() and (queue is None or len(queue) == 0):
            self._send_prompt(text)
            return "sent"
        if self._can_steer_now():
            self._send_steering(text)
            logger.debug("Assistant: {} prompt steered the running turn", source)
            return "steered"
        if queue is None:
            return "ignored"
        queue.push(text)
        logger.debug("Assistant: queued {} prompt ({} waiting)", source, len(queue))
        return "queued"

    def _can_send_now(self) -> bool:
        """Idle: no turn running or cancelling, and no permission card waiting."""
        return (not self._is_busy and not self._pending_permission_widgets
                and not getattr(self, "_work_cards", None))

    def _can_steer_now(self) -> bool:
        """A prompt that arrives now may join the running turn.

        Not while a cancel settles or a permission or work card waits: the turn
        is stopped there, and a spoken word may be meant for the card. Not past
        prompts already waiting either, so nothing overtakes them.
        """
        queue = self.voice_queue
        return bool(
            self._is_busy and self._accepting_input
            and not self._pending_permission_widgets
            and not getattr(self, "_work_cards", None)
            and (queue is None or (len(queue) == 0 and not queue.held))
            and self._can_steer()
        )

    def _drain_voice_queue(self) -> None:
        """Send the next queued prompt, if not paused or held and the session is idle."""
        queue = self.voice_queue
        if queue is None or queue.paused or queue.held or not self._can_send_now():
            return
        item = queue.pop_next()
        if item is not None:
            self._send_prompt(item.text)

    def drain_voice_queue(self) -> None:
        """Send the next queued voice prompt if the session is idle (e.g. right
        after a queue was handed over to this widget)."""
        self._drain_voice_queue()

    def show_system_notice(self, text: str) -> None:
        """Append ``text`` to the chat as a system notice."""
        self._append_system_message(text)

    @Slot()
    def _on_send_queued(self) -> None:
        """The strip's "Send queued" button: lift the pause (and any hold) and
        send one."""
        if self.voice_queue is not None:
            self.voice_queue.resume()
            self.voice_queue.release()
        self._drain_voice_queue()

    def _bus_wait_reason(self) -> str | None:
        """Why a message from another agent cannot start a turn now, or None.

        It waits for a running turn, for any open permission, work or
        question card, for prompts the user queued (even paused or held
        ones: those are the user's and go first), and for a draft in the
        input box.
        """
        if self.agent.is_busy() or self._is_busy:
            return "agent busy — try again"
        if (self._pending_permission_widgets or self._pending_question_widgets
                or getattr(self, "_work_cards", None)):
            return "waiting for your answer on a card above"
        queue = self.voice_queue
        if queue is not None and len(queue):
            return "your queued messages go first"
        if self.input_field.toPlainText().strip():
            return "send or clear your draft first"
        return None

    def _submit_bus_prompt(self, text: str) -> bool:
        """Inject a bus-delivered prompt into the session, as if the user typed it.

        Returns False (without side effects) when ``_bus_wait_reason`` names a
        reason to wait; the endpoint keeps the message queued as a card.
        """
        text = text.strip()
        if not text:
            return False
        if self._bus_wait_reason() is not None:
            return False
        self._send_prompt(text)
        return True

    def _flush_bus_on_completion(self) -> None:
        """When a query finishes, flush bus messages queued while busy.

        "auto" policy: flush everything queued (existing behavior). "queue"
        policy: only flush messages from senders whitelisted via "Always
        accept" -- everything else stays as an interactive card awaiting
        the user's Accept/Dismiss. Either way, the badge count is
        re-emitted afterward so it stays truthful (the per-message
        ``message_auto_accepted`` handler already emits it per drained
        message, but this final emission guarantees the settled count).

        The voice queue goes first: while it holds unpaused prompts, bus
        messages wait for a later completion.
        """
        queue = self.voice_queue
        voice_first = (
            queue is not None and len(queue) and not queue.paused and not queue.held
        )
        if not voice_first:
            if self.bus_endpoint.policy == "auto":
                self.bus_endpoint.flush_pending()
            else:
                self.bus_endpoint.flush_whitelisted()
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _on_bus_message_queued(self, sender: str, message: str) -> None:
        """A message is pending (either "queue" policy, or "auto" policy
        with the session busy) -- render an interactive Accept/Dismiss card."""
        entry = self._bus_card_model.add_pending(sender, message)
        frame = self._append_bus_message_card(sender, message, auto=False, entry=entry)
        self._bus_card_widgets[id(entry)] = frame
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _on_bus_message_auto_accepted(self, sender: str, message: str) -> None:
        """A message was auto-submitted -- render a non-interactive card.

        If this message already had a pending card (queued while busy under
        "auto" policy, now flushed on completion), replace that stale card
        instead of leaving two cards for the same message.
        """
        stale_entry = self._bus_card_model.take_pending(sender, message)
        if stale_entry is not None:
            stale_frame = self._bus_card_widgets.pop(id(stale_entry), None)
            if stale_frame is not None:
                stale_frame.deleteLater()

        entry = self._bus_card_model.add_auto(sender, message)
        frame = self._append_bus_message_card(sender, message, auto=True, entry=entry)
        self._bus_card_widgets[id(entry)] = frame
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _append_bus_message_card(
        self, sender: str, message: str, *, auto: bool, entry: BusCardEntry
    ) -> QFrame:
        """Render one inline agent-message card into the chat transcript.

        The transcript is already a QVBoxLayout stack of live widgets (see
        _create_card / _add_widget, and TaskCard/PermissionRequestWidget for
        precedent) rather than a single HTML QTextEdit, so an interactive
        card with real buttons drops straight into that same mechanism --
        no separate widget region is needed.
        """
        palette = self.palette()
        base = palette.color(QPalette.ColorRole.Base)
        is_dark = base.lightness() < 128
        bg = "#2a2a2a" if is_dark else "#f5f5f5"

        card = QFrame()
        card.setObjectName("busMessageCard")
        card.setFrameShape(QFrame.Shape.NoFrame)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        card.setStyleSheet(
            f"QFrame#busMessageCard {{ background: {bg}; border-left: 4px solid #f9a825; "
            f"border-radius: 4px; padding: 8px 12px; }}"
        )

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(4)

        timestamp = datetime.now().strftime("%H:%M")
        header = QLabel(f"⚡ from {sender} · {timestamp}")
        header.setStyleSheet(
            f"font-weight: bold; font-size: {scaled_pt(8)}pt; color: #f9a825; "
            f"letter-spacing: 1px;"
        )
        card_layout.addWidget(header)

        body = QLabel(self._escape_html(message))
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        card_layout.addWidget(body)

        if auto:
            note = QLabel("auto-accepted")
            note.setStyleSheet(
                f"color: #888; font-style: italic; font-size: {scaled_pt(8)}pt;"
            )
            card_layout.addWidget(note)
        else:
            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, 4, 0, 0)
            btn_row.setSpacing(8)
            accept_btn = QPushButton("Accept")
            always_accept_btn = QPushButton("Always accept")
            dismiss_btn = QPushButton("Dismiss")
            btn_row.addWidget(accept_btn)
            btn_row.addWidget(always_accept_btn)
            btn_row.addWidget(dismiss_btn)
            btn_row.addStretch(1)
            card_layout.addLayout(btn_row)

            busy_note = QLabel("")
            busy_note.setStyleSheet(
                f"color: #ff6666; font-size: {scaled_pt(8)}pt;"
            )
            busy_note.hide()
            card_layout.addWidget(busy_note)

            accept_btn.clicked.connect(
                lambda: self._on_bus_card_accept(entry, card, busy_note)
            )
            always_accept_btn.clicked.connect(
                lambda: self._on_bus_card_always_accept(entry, sender)
            )
            dismiss_btn.clicked.connect(
                lambda: self._on_bus_card_dismiss(entry, card)
            )

        self._add_widget(card)
        return card

    def _on_bus_card_accept(
        self, entry: BusCardEntry, card: QFrame, busy_note: QLabel
    ) -> None:
        """Accept button: submit this card's message via the endpoint.

        On refusal (session went busy between render and click) the card
        stays and shows a transient note; on success the card is removed.
        """
        index = self._bus_card_model.pending_index_of(entry)
        if index is None:
            return
        if self.bus_endpoint.accept(index):
            self._bus_card_model.remove(entry)
            self._bus_card_widgets.pop(id(entry), None)
            card.deleteLater()
        else:
            busy_note.setText(self._bus_wait_reason() or "could not send — try again")
            busy_note.show()
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _on_bus_card_always_accept(self, entry: BusCardEntry, sender: str) -> None:
        """Always accept button: whitelist ``sender`` and drain their
        already-pending messages.

        ``endpoint.always_accept`` emits ``message_auto_accepted`` per
        drained message *synchronously*, and that signal is already wired
        (in ``__init__``) to ``_on_bus_message_auto_accepted``, which does
        the FIFO ``take_pending`` + ``add_auto`` swap -- removing each
        drained message's stale interactive card (including this one, if
        its message drains) and replacing it with a non-interactive "auto"
        card. So by the time ``always_accept`` returns here, the model is
        already reconciled for the common case.

        ``prune_pending_not_in`` runs afterward purely as a safety net for
        an edge case ``take_pending``'s FIFO match can't disambiguate:
        duplicate (sender, message) pairs among this sender's pending cards.
        It removes any leftover stale pending entries not in the endpoint's
        post-drain ``pending()`` list and deletes their frames. This must
        run after the drain (not before/instead of it) so it reconciles
        against the *post-drain* pending list.
        """
        self.bus_endpoint.always_accept(sender)
        stale = self._bus_card_model.prune_pending_not_in(self.bus_endpoint.pending())
        for stale_entry in stale:
            stale_frame = self._bus_card_widgets.pop(id(stale_entry), None)
            if stale_frame is not None:
                stale_frame.deleteLater()
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _on_bus_card_dismiss(self, entry: BusCardEntry, card: QFrame) -> None:
        """Dismiss button: drop the message without submitting; grey the card."""
        index = self._bus_card_model.pending_index_of(entry)
        if index is not None:
            self.bus_endpoint.dismiss(index)
        self._bus_card_model.mark_dismissed(entry)
        card.setEnabled(False)
        effect = QGraphicsOpacityEffect(card)
        effect.setOpacity(0.4)
        card.setGraphicsEffect(effect)
        self.bus_pending_changed.emit(self._bus_card_model.pending_count())

    def _warm_models(self, info) -> None:
        """Fill a cold model cache once, off the GUI thread (no-op while one runs)."""
        from lightfall.utils.threads import QThreadFuture

        running = getattr(self, "_models_future", None)
        if running is not None and running.isRunning():
            return
        self._models_future = QThreadFuture(
            lambda: info.list_models(),
            except_slot=lambda exc: logger.info("Model list warm-up failed: {}", exc),
            name="assistant-warm-models", log_exceptions=False,
        )
        self._models_future.start()

    def _refresh_models(self) -> None:
        """Re-query the backend's model list off the GUI thread.

        The next menu open shows the refreshed cache.
        """
        from lightfall.utils.threads import QThreadFuture

        info = self.backend_info
        self._models_future = QThreadFuture(
            lambda: info.list_models(refresh=True),
            except_slot=lambda exc: logger.info("Model refresh failed: {}", exc),
            name="assistant-refresh-models", log_exceptions=False,
        )
        self._models_future.start()

    # --- sign-in hint (agy) ------------------------------------------------------

    def _check_sign_in(self, refresh: bool = False) -> None:
        """agy only: check sign-in off the GUI thread; hint if signed out.

        Claude's credentials are checked before the widget is built. agy's check
        runs ``agy models`` (up to 30 s), so without this a signed-out user only
        learns it from the first turn's error.
        """
        from lightfall.agents.backends.select import AGY
        from lightfall.utils.threads import QThreadFuture

        info = self.backend_info
        if info.kind != AGY:
            return
        self._auth_generation += 1
        gen = self._auth_generation
        self._auth_future = QThreadFuture(
            lambda: info.auth_status(refresh=refresh),
            callback_slot=lambda status, g=gen: self._on_auth_status(status, g),
            except_slot=lambda exc: logger.info("Assistant sign-in check failed: {}", exc),
            name="assistant-auth-check", log_exceptions=False,
        )
        self._auth_future.start()

    @gui_thread_only
    def _on_auth_status(self, status, generation: int) -> None:
        """Result of ``_check_sign_in``; dropped if superseded or the widget is gone."""
        if not shiboken6.isValid(self) or generation != self._auth_generation:
            return
        if status.ok:
            self._clear_sign_in_hint()
        else:
            self._show_sign_in_hint(status.detail)

    def _on_turn_completed_sign_in(self) -> None:
        """A turn worked, so agy is signed in: drop the hint and any check still out."""
        self._auth_generation += 1
        self._clear_sign_in_hint()

    def _show_sign_in_hint(self, detail: str) -> None:
        hint = self._sign_in_hint
        if hint is not None and shiboken6.isValid(hint):
            return
        name = self.backend_info.display_name
        card = QFrame()
        card.setObjectName("assistantSignInHint")
        card.setStyleSheet(
            "QFrame#assistantSignInHint { border-left: 4px solid #f9a825; "
            "border-radius: 4px; padding: 8px 12px; }"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(0, 0, 0, 0)
        # AgyInfo.auth_status reports a real sign-in failure as "Not signed in: ...";
        # other failures (agy missing, a timed-out check) must not blame sign-in.
        action = (f"Sign in to {name}" if detail.startswith("Not signed in")
                  else f"Check {name}")
        text = QLabel(f"{detail}\n{action} in Settings → Assistant.")
        text.setWordWrap(True)
        layout.addWidget(text)
        row = QHBoxLayout()
        button = QPushButton("Open Settings…")
        button.clicked.connect(self._open_assistant_settings)
        row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)
        self._sign_in_hint = card
        self._add_widget(card)

    def _clear_sign_in_hint(self) -> None:
        hint, self._sign_in_hint = self._sign_in_hint, None
        if hint is not None and shiboken6.isValid(hint):
            hint.hide()
            hint.setParent(None)
            hint.deleteLater()

    def _open_assistant_settings(self) -> None:
        """Open Settings → Assistant, then check sign-in again (bypassing the cache)."""
        from lightfall.ui.preferences import dialog as prefs_dialog

        prefs_dialog.PreferencesDialog(self.window(), initial_page="claude").exec()
        self._check_sign_in(refresh=True)

    def _set_busy_state(self, busy: bool, status_text: str = "", *,
                        accept_input: bool = True) -> None:
        """Set the busy state of the widget.

        Args:
            busy: True if a query is in progress.
            status_text: Text to show in the input field placeholder.
            accept_input: While busy, keep the input live so the user can steer
                the turn (Enter) or queue a message (Ctrl+Enter). False while a
                cancel settles.
        """
        self._is_busy = busy
        self._accepting_input = accept_input

        if busy:
            # Show status as placeholder; the input stays live for steering
            status = status_text or "Processing..."
            self.input_field.setEnabled(accept_input)
            self.input_field.setPlaceholderText(
                f"{status}  Enter adds a message now, Ctrl+Enter after this turn"
                if accept_input else status
            )
            self.send_button.setIcon(qta.icon("mdi6.stop"))
            self.send_button.setToolTip("Cancel this turn")
            self.send_button.setAccessibleName("Cancel")
            self.send_button.setEnabled(True)
            self.stop_menu_button.setVisible(accept_input)
            self.reset_button.setEnabled(False)
            self.tune_button.setEnabled(False)
            self.compact_button.setEnabled(False)
        else:
            # Enable input, restore placeholder, change button back
            self.input_field.setEnabled(True)
            self.input_field.setPlaceholderText(self._default_placeholder)
            self.send_button.setIcon(qta.icon("mdi6.send"))
            self.send_button.setToolTip("Send your message")
            self.send_button.setAccessibleName("Send")
            self.send_button.setEnabled(True)
            self.stop_menu_button.hide()
            self.reset_button.setEnabled(True)
            self.tune_button.setEnabled(True)
            self.compact_button.setEnabled(True)
            if self._compact_note is not None:  # the turn ended without a summary
                safe_call(self._compact_note, "setText", "Nothing was compacted")
                self._compact_note = None
            self.input_field.setFocus()

    @Slot(str)
    def _on_message(self, message: str) -> None:
        """Handle message from Claude."""
        self._append_assistant_message(message)

    @Slot(str)
    def _on_thinking(self, thinking: str) -> None:
        """Handle thinking block from Claude."""
        self._append_thinking_message(thinking)

    @Slot(str, str)
    def _on_partial_block_started(self, block_id: str, kind: str) -> None:
        """Begin a streamed text or thinking bubble."""
        if kind == "text":
            frame = self._create_card(
                "",  # filled in as deltas arrive
                accent="#9c27b0",
                label=self.speaker_name,
                label_color="#9c27b0",
                actions=True,  # usable once the block is complete
            )
        elif kind == "thinking":
            frame = self._create_card(
                "", label="Thinking", italic=True, small=True,
            )
        else:
            return
        # _create_card returns the outer QFrame; the body QLabel is the
        # last widget added to its layout by _create_card.
        label = self._find_body_label(frame)
        if label is None:
            return
        self._streaming_bubbles[block_id] = _StreamingBubble(
            kind=kind, frame=frame, label=label, buffer=""
        )
        if kind == "thinking":
            self._register_verbose_widget(frame)
        self._add_widget(frame)

    @Slot(str, str)
    def _on_partial_text(self, block_id: str, delta: str) -> None:
        bubble = self._streaming_bubbles.get(block_id)
        if bubble is None or bubble.kind != "text":
            return
        bubble.buffer += delta
        # Plain text during streaming — markdown render once on finish.
        bubble.label.setText(self._escape_html(bubble.buffer))
        self._scroll_to_bottom_if_needed()

    @Slot(str, str)
    def _on_partial_thinking(self, block_id: str, delta: str) -> None:
        bubble = self._streaming_bubbles.get(block_id)
        if bubble is None or bubble.kind != "thinking":
            return
        bubble.buffer += delta
        bubble.label.setText(self._escape_html(bubble.buffer))
        self._scroll_to_bottom_if_needed()

    @Slot(str)
    def _on_partial_block_finished(self, block_id: str) -> None:
        bubble = self._streaming_bubbles.pop(block_id, None)
        if bubble is None:
            return
        if not bubble.buffer:
            # Empty bubble — no content ever arrived. Remove the ghost
            # card so the AssistantMessage path's card stands alone.
            if bubble.frame in self._verbose_widgets:
                self._verbose_widgets.remove(bubble.frame)
            bubble.frame.deleteLater()
            return
        if bubble.kind == "text":
            # One markdown render at end — see spec for the perf rationale.
            from lightfall.claude.markdown import render_markdown
            bubble.label.setText(render_markdown(bubble.buffer))
            self._set_message_source(bubble.frame, bubble.buffer)
        elif bubble.kind == "thinking":
            # Thinking stays plaintext, but re-render once without the trailing
            # newline(s) the model appends — otherwise _escape_html's "\n"->"<br>"
            # leaves a stray blank line at the end of the fragment.
            bubble.label.setText(self._escape_html(bubble.buffer.rstrip()))

    @Slot(str, dict)
    def _on_tool_called(self, tool_name: str, tool_input: dict) -> None:
        """Handle tool call."""
        # The Task tool is represented by its own inline card (TaskCard);
        # the generic "Using tool" notice would duplicate that.
        if tool_name == "Task":
            return
        # Simplify tool name for display
        display_name = tool_name.replace("mcp__qt__", "")
        self._register_verbose_widget(
            self._append_system_message(f"Using tool: {display_name}")
        )

    @Slot(str, dict)
    def _on_tool_result(self, tool_use_id: str, payload: dict) -> None:
        """Show any images a tool returned (screenshots), even with verbose off.

        The rest of a tool result is for the assistant, not the chat."""
        from lightfall.claude.widgets.tool_image import ToolImage, tool_result_images

        for pixmap in tool_result_images(payload.get("content")):
            self._add_widget(ToolImage(pixmap))

    @Slot(str, str, str)
    def _on_task_started(
        self, task_id: str, description: str, tool_use_id: str
    ) -> None:
        card = TaskCard(task_id, description)
        self._task_cards[task_id] = card
        if tool_use_id:
            self._task_tool_use_ids[tool_use_id] = task_id
        self._add_widget(card)

    @Slot(str, str, dict, str)
    def _on_task_progress(
        self, task_id: str, description: str, usage: dict, last_tool: str
    ) -> None:
        card = self._task_cards.get(task_id)
        if card is not None:
            card.update_progress(description, dict(usage), last_tool)

    @Slot(str, str, str, str, dict)
    def _on_task_finished(
        self,
        task_id: str,
        status: str,
        summary: str,
        output_file: str,
        usage: dict,
    ) -> None:
        card = self._task_cards.get(task_id)
        if card is not None:
            card.mark_finished(status, summary, output_file, dict(usage))

    @Slot(str)
    def _on_error(self, error: str) -> None:
        """Handle error."""
        self._turn_errored = True
        # Don't fire queued prompts into back-to-back failures (e.g. auth).
        if self.voice_queue is not None:
            self.voice_queue.pause()
        self._append_error_message(error)
        if not self.agent.is_busy():
            # The error ended the turn: release its waits and close what it left
            # open, as a cancel does. (A failed steering send leaves the turn
            # running, and its cards with it.)
            manager = getattr(self.agent, "permission_manager", None)
            if manager is not None:
                manager.cancel_all_pending()
            self._finalize_open_fragments(cancelled=True)
            self._withdraw_stale_cards()
        self._set_busy_state(False)
        self._finish_soft_stop()

    def _finalize_open_fragments(self, cancelled: bool) -> None:
        """Close what a turn left open: render streaming bubbles; on cancel, stop task cards.

        Normal completion leaves task cards alone: a background subagent can
        still report after the turn ends.
        """
        for block_id in list(self._streaming_bubbles):
            self._on_partial_block_finished(block_id)
        if cancelled:
            for card in self._task_cards.values():
                if card.is_running:
                    card.mark_finished("stopped", "Cancelled", "", {})

    @Slot()
    def _on_query_completed(self) -> None:
        """Handle query completion."""
        self._finalize_open_fragments(cancelled=False)
        self._withdraw_stale_cards()
        self._set_busy_state(False)
        self._finish_soft_stop()
        # A turn that finished without error lifts a sticky error pause.
        if not self._turn_errored and self.voice_queue is not None:
            self.voice_queue.resume()
        # Runs before _flush_bus_on_completion (connected later), so the
        # voice queue drains ahead of AgentBus messages.
        self._drain_voice_queue()

    @Slot(bool)
    def _on_turn_started(self, unprompted: bool) -> None:
        """A turn began while the chat looked idle: show it as busy.

        ``unprompted``: the session started the turn itself (e.g. a background
        task finished), so say why output is appearing. Otherwise it is a
        prompt that was still queued, e.g. one sent before a cancel.
        """
        if self._is_busy:
            return
        if unprompted:
            self._append_system_message(
                f"{self.speaker_name} is responding to a background event "
                "(e.g. a background task finished)"
            )
        self._turn_errored = False
        self._set_busy_state(True, f"{self.speaker_name} is working...")
        self.query_started.emit()

    @Slot()
    def _on_query_cancelled(self) -> None:
        """Handle query cancellation."""
        self._finalize_open_fragments(cancelled=True)
        self._append_system_message("Query cancelled")
        self._withdraw_stale_cards()
        self._set_busy_state(False)
        self._finish_soft_stop()
        # Stop keeps the queue; the next prompt goes once the stop settles.
        self._drain_voice_queue()

    # --- Permission handling ---

    @Slot(str, str, dict)
    def _on_permission_requested(
        self,
        request_id: str,
        tool_name: str,
        tool_input: dict
    ) -> None:
        """
        Handle permission request from the agent.

        Creates an inline permission widget and shows it.
        """
        # Store tool name for "Always Allow" functionality
        self._pending_tool_names[request_id] = tool_name

        # Create permission widget
        manager = getattr(self.agent, "permission_manager", None)
        note = manager.grant_note(request_id) if hasattr(manager, "grant_note") else ""
        widget = PermissionRequestWidget(request_id, tool_name, tool_input, note=note)
        widget.allowed.connect(self._on_permission_allowed)
        widget.denied.connect(self._on_permission_denied)

        # Track the widget
        self._pending_permission_widgets[request_id] = widget

        # Add to container and show
        self._permission_layout.addWidget(widget)
        self._permission_container.show()

        # Update status in input field placeholder
        display_name = self._format_tool_name(tool_name)
        self.input_field.setPlaceholderText(f"Awaiting approval: {display_name}")

        # Add message to chat about the pending request
        self._append_system_message(f"Tool '{display_name}' is requesting permission...")

        # Emit signal for external listeners
        self.approval_needed.emit(request_id, tool_name, tool_input)
        self.card_opened.emit("approval")
        self._emit_cards_changed()

        # Focus the widget for keyboard shortcuts
        widget.setFocus()

    @Slot(str, bool)
    def _on_permission_allowed(self, request_id: str, always_allow: bool) -> None:
        """Handle user allowing a permission request."""
        tool_name = self._pending_tool_names.get(request_id, "")

        # If "Always Allow" was selected, add to the list
        if always_allow and tool_name:
            self.agent.add_always_allowed_tool(tool_name)

        # Respond to the agent
        self.agent.respond_to_permission(request_id, allowed=True, always=always_allow)

        # Update chat
        display_name = self._format_tool_name(tool_name)
        status = "Always Allowed" if always_allow else "Allowed"
        self._append_system_message(f"\u2713 {status}: {display_name}")

        # Emit signal for external listeners
        self.approval_resolved.emit(request_id, True)

        # Clean up
        self._cleanup_permission_widget(request_id)

    @Slot(str, str)
    def _on_permission_denied(self, request_id: str, reason: str) -> None:
        """Handle user denying a permission request."""
        tool_name = self._pending_tool_names.get(request_id, "")

        # Respond to the agent
        self.agent.respond_to_permission(
            request_id, allowed=False, message=reason
        )

        # Update chat
        display_name = self._format_tool_name(tool_name)
        self._append_system_message(f"\u2717 Denied: {display_name}")

        # Emit signal for external listeners
        self.approval_resolved.emit(request_id, False)

        # Clean up
        self._cleanup_permission_widget(request_id)

    @Slot(str)
    def _on_permission_expired(self, request_id: str) -> None:
        """A request ended unanswered (timed out or cancelled): withdraw its card."""
        tool_name = self._pending_tool_names.get(request_id)
        if request_id in getattr(self, "_work_cards", {}):
            self._append_system_message("✗ Work proposal expired unanswered")
            self._remove_work_card(request_id)
            return
        if request_id in self._pending_question_widgets:
            self._append_system_message("✗ Question expired unanswered")
            self._cleanup_question_widget(request_id)
            self._drain_voice_queue()
            return
        if request_id not in self._pending_permission_widgets:
            return
        display_name = self._format_tool_name(tool_name) if tool_name else "tool"
        self._append_system_message(f"✗ Approval expired: {display_name}")
        self.approval_resolved.emit(request_id, False)
        self._cleanup_permission_widget(request_id)

    def _cleanup_permission_widget(self, request_id: str) -> None:
        """Remove a permission widget after it's been resolved."""
        # Remove from tracking
        self._pending_tool_names.pop(request_id, None)
        widget = self._pending_permission_widgets.pop(request_id, None)
        self._emit_cards_changed()

        if widget:
            # Remove from layout (will be deleted)
            self._permission_layout.removeWidget(widget)
            widget.deleteLater()

        # Hide container if no more pending approvals or questions
        if not self._has_docked_cards():
            self._permission_container.hide()
        if (
            not self._pending_permission_widgets
            and not self._pending_question_widgets
        ):
            # Update placeholder to show working state
            self.input_field.setPlaceholderText(f"{self.speaker_name} is working...")
        # A card resolved while idle may have been the only thing holding the queue.
        self._drain_voice_queue()

    def _withdraw_stale_cards(self) -> None:
        """Drop permission/question cards left over from a turn that has ended.

        A Stop releases pending permission waits without emitting
        ``permission_expired``, so without this the card would linger and keep
        ``_can_send_now`` False forever.
        """
        for request_id in list(getattr(self, "_pending_permission_widgets", {})):
            self._cleanup_permission_widget(request_id)
        for request_id in list(getattr(self, "_pending_question_widgets", {})):
            self._cleanup_question_widget(request_id)
        # Proposals nobody answered go too; the card of work that was approved
        # stays (docked while in force, then in the chat as the record).
        for request_id in list(getattr(self, "_work_cards", {})):
            self._remove_work_card(request_id)

    def _has_docked_cards(self) -> bool:
        return bool(
            self._pending_permission_widgets
            or self._pending_question_widgets
            or getattr(self, "_work_cards", None)
            or getattr(self, "_active_work_card", None) is not None
        )

    # --- Work proposals (plan-then-approve) ---

    @Slot(str, dict)
    def _on_work_approval_requested(self, request_id: str, view: dict) -> None:
        """Show a multi-step work proposal for one approval."""
        card = WorkProposalWidget(request_id, view)
        card.approved.connect(self._on_work_approved)
        card.declined.connect(self._on_work_declined)
        card.revoke_requested.connect(
            lambda _rid: self._end_work_grant("revoked by the user"))
        card.expired.connect(lambda _rid: self._end_work_grant("its time limit passed"))
        self._work_cards[request_id] = card
        self._permission_layout.addWidget(card)
        self._permission_container.show()
        self.input_field.setPlaceholderText("Awaiting approval: proposed work")
        self._append_system_message(
            f"{self.speaker_name} proposes work for one approval: {view.get('title', '')}")
        self.approval_needed.emit(request_id, "lightfall_propose_work", view)
        self.card_opened.emit("approval")
        self._emit_cards_changed()
        card.setFocus()

    def _on_work_approved(self, request_id: str) -> None:
        card = self._work_cards.get(request_id)
        respond = getattr(self.agent, "respond_to_work_approval", None)
        if callable(respond):
            respond(request_id, True, "")
        title = card.view.get("title", "") if card is not None else ""
        self._append_system_message(f"✓ Approved work: {title}")
        self.approval_resolved.emit(request_id, True)
        self.input_field.setPlaceholderText(f"{self.speaker_name} is working...")

    def _on_work_declined(self, request_id: str, reason: str) -> None:
        card = self._work_cards.get(request_id)
        respond = getattr(self.agent, "respond_to_work_approval", None)
        if callable(respond):
            respond(request_id, False, reason)
        title = card.view.get("title", "") if card is not None else ""
        self._append_system_message(
            f"✗ Declined work: {title}" + (f" ({reason})" if reason else ""))
        self.approval_resolved.emit(request_id, False)
        self._remove_work_card(request_id)
        self.input_field.setPlaceholderText(f"{self.speaker_name} is working...")

    def _remove_work_card(self, request_id: str) -> None:
        card = self._work_cards.pop(request_id, None)
        self._emit_cards_changed()
        if card is not None:
            self._permission_layout.removeWidget(card)
            card.deleteLater()
        if not self._has_docked_cards():
            self._permission_container.hide()
        self._drain_voice_queue()

    def _end_work_grant(self, reason: str) -> None:
        end = getattr(self.agent, "end_work_grant", None)
        if callable(end):
            end(reason)

    @Slot(object)
    def _on_grant_changed(self, grant) -> None:
        """A grant came into force, was used, or ended: keep its card in step."""
        if grant is None:
            return
        active = self._active_work_card
        if active is not None and active.grant is grant:
            if grant.ended is None:
                active.refresh()
                return
            # Ended: the card leaves the dock and stays in the chat as the record.
            active.set_ended()
            self._active_work_card = None
            self._permission_layout.removeWidget(active)
            self._add_widget(active)
            self._append_system_message(f"Approved work ended: {grant.ended}")
            if not self._has_docked_cards():
                self._permission_container.hide()
            return
        if grant.ended is not None:
            return  # a grant we never showed (or already filed)
        # A new grant: it belongs to the card the user just approved.
        for request_id, card in list(self._work_cards.items()):
            if card.state == "approved":
                del self._work_cards[request_id]
                self._emit_cards_changed()
                card.set_grant(grant)
                self._active_work_card = card
                self._drain_voice_queue()
                return

    @Slot(str, list)
    def _on_question_requested(
        self, request_id: str, questions: list
    ) -> None:
        """Render an AskUserQuestion in the permission container."""
        widget = QuestionRequestWidget(request_id, questions, speaker=self.speaker_name)
        widget.submitted.connect(self._on_question_submitted)
        widget.cancelled.connect(self._on_question_cancelled)
        self._pending_question_widgets[request_id] = widget
        self._permission_layout.addWidget(widget)
        self._permission_container.show()
        self.card_opened.emit("question")
        self._emit_cards_changed()
        widget.setFocus()

    @Slot(str, dict)
    def _on_question_submitted(
        self, request_id: str, answers: dict
    ) -> None:
        self.agent.respond_to_question(request_id, dict(answers))
        self._cleanup_question_widget(request_id)

    @Slot(str)
    def _on_question_cancelled(self, request_id: str) -> None:
        self.agent.respond_to_question(request_id, None)
        self._cleanup_question_widget(request_id)

    def _cleanup_question_widget(self, request_id: str) -> None:
        widget = self._pending_question_widgets.pop(request_id, None)
        self._emit_cards_changed()
        if widget is not None:
            self._permission_layout.removeWidget(widget)
            widget.deleteLater()
        # Hide the container only if nothing else is using it.
        if not self._has_docked_cards():
            self._permission_container.hide()

    def open_card_count(self) -> int:
        """Approval, work and question cards waiting for the user."""
        return (len(self._pending_permission_widgets)
                + len(self._pending_question_widgets)
                + len(getattr(self, "_work_cards", {})))

    def _emit_cards_changed(self) -> None:
        self.cards_changed.emit(self.open_card_count())

    def _format_tool_name(self, name: str) -> str:
        """Format tool name for display (strip MCP prefixes)."""
        if name.startswith("mcp__"):
            parts = name.split("__")
            if len(parts) >= 3:
                return parts[-1]
        return name

    def _get_theme_colors(self) -> dict:
        """Get theme-aware colors from the system palette."""
        palette = self.palette()

        # Get base colors
        text_color = palette.color(QPalette.ColorRole.Text).name()
        link_color = palette.color(QPalette.ColorRole.Link).name()

        # Create muted version for system messages (mix with background)
        text_rgb = palette.color(QPalette.ColorRole.Text)
        bg_rgb = palette.color(QPalette.ColorRole.Base)

        # Blend text with background for muted color
        muted_r = int(text_rgb.red() * 0.6 + bg_rgb.red() * 0.4)
        muted_g = int(text_rgb.green() * 0.6 + bg_rgb.green() * 0.4)
        muted_b = int(text_rgb.blue() * 0.6 + bg_rgb.blue() * 0.4)
        muted_color = f"rgb({muted_r}, {muted_g}, {muted_b})"

        return {
            "user": link_color,  # Use link color for user messages (blue in light, brighter in dark)
            "assistant": text_color,  # Normal text color
            "system": muted_color,  # Muted text
            "error": "#ff4444" if palette.color(QPalette.ColorRole.Base).lightness() > 128 else "#ff6666"  # Red, adjusted for theme
        }

    # --- Card / message widget builders ---

    def _create_card(
        self,
        body_html: str,
        *,
        accent: str = "",
        label: str = "",
        label_color: str = "",
        italic: bool = False,
        small: bool = False,
        actions: bool = False,
    ) -> QFrame:
        """Create a styled card widget (fragment-style box with accent bar).

        Returns a QFrame with a colored left border, label, and rich-text body.
        ``actions``: give the card the copy / quote buttons of a chat message
        (see ``_add_message_actions``; set the text they act on with
        ``_set_message_source``).
        """
        palette = self.palette()
        base = palette.color(QPalette.ColorRole.Base)
        is_dark = base.lightness() < 128
        bg = "#2a2a2a" if is_dark else "#f5f5f5"

        card = QFrame()
        card.setObjectName("chatCard")
        card.setFrameShape(QFrame.Shape.NoFrame)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        border_left = f"border-left: 4px solid {accent}; " if accent else ""
        card.setStyleSheet(
            f"QFrame#chatCard {{ background: {bg}; {border_left}"
            f"border-radius: 4px; padding: 8px 12px; }}"
        )

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(2)

        if label:
            lbl = QLabel(label.upper())
            lc = label_color or "#888"
            lbl.setStyleSheet(
                f"font-weight: bold; font-size: {scaled_pt(8)}pt; color: {lc}; "
                f"letter-spacing: 1px;"
            )
            if actions:
                header = QHBoxLayout()
                header.setContentsMargins(0, 0, 0, 0)
                header.addWidget(lbl)
                header.addStretch(1)
                header.addWidget(self._add_message_actions(card))
                card_layout.addLayout(header)
            else:
                card_layout.addWidget(lbl)

        body_label = QLabel()
        body_label.setWordWrap(True)
        body_label.setTextFormat(Qt.TextFormat.RichText)
        body_label.setOpenExternalLinks(True)
        body_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        body_label.setCursor(Qt.CursorShape.IBeamCursor)
        body_label.setText(body_html)
        body_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )

        style_parts = []
        if italic:
            style_parts.append("font-style: italic;")
        if small:
            style_parts.append(f"font-size: {scaled_pt(9)}pt;")
        if style_parts:
            body_label.setStyleSheet(" ".join(style_parts))

        card_layout.addWidget(body_label)
        return card

    # --- Per-message actions (copy, quote, send again) ---

    def _add_message_actions(self, card: QFrame) -> QWidget:
        """The row of small buttons in a message card's header, shown on hover."""
        from PySide6.QtWidgets import QToolButton

        bar = QWidget()
        bar.setObjectName("messageActions")
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)

        def button(key: str, icon: str, tip: str, slot) -> None:
            b = QToolButton()
            b.setIcon(qta.icon(icon))
            b.setAutoRaise(True)
            b.setFixedSize(20, 18)
            b.setIconSize(QSize(13, 13))
            b.setToolTip(tip)
            b.setAccessibleName(tip)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False: slot(card))
            b.setProperty("action", key)
            row.addWidget(b)

        button("copy", "mdi6.content-copy",
               "Copy this message (or the part you selected)", self._copy_message)
        button("quote", "mdi6.format-quote-close",
               "Quote this message (or the part you selected) in your reply",
               self._quote_message)
        button("resend", "mdi6.replay", "Send this message again", self._resend_message)
        row.itemAt(2).widget().hide()  # shown for the user's own messages only

        # Keep the header the same height whether or not the buttons show.
        policy = bar.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        bar.setSizePolicy(policy)
        bar.hide()
        card._message_actions = bar
        card._message_source = ""
        card._message_prompt = None
        card.installEventFilter(self)
        return bar

    def eventFilter(self, obj, event) -> bool:
        bar = getattr(obj, "_message_actions", None)
        if bar is not None and shiboken6.isValid(bar):
            if event.type() == event.Type.Enter:
                bar.setVisible(bool(obj._message_source))
            elif event.type() == event.Type.Leave:
                bar.hide()
        return super().eventFilter(obj, event)

    @staticmethod
    def _set_message_source(card: QFrame, text: str, prompt: str | None = None) -> None:
        """What a card's actions act on: its plain ``text``; ``prompt`` (a user
        message, attachments included) also allows sending it again."""
        card._message_source = text
        card._message_prompt = prompt
        bar = getattr(card, "_message_actions", None)
        if bar is not None:
            for b in bar.findChildren(QWidget):
                if b.property("action") == "resend":
                    b.setVisible(prompt is not None)

    def _message_text(self, card: QFrame) -> str:
        """The part of the message the user selected, else all of it."""
        body = self._find_body_label(card)
        if body is not None and body.hasSelectedText():
            return body.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
        return getattr(card, "_message_source", "")

    def _copy_message(self, card: QFrame) -> None:
        text = self._message_text(card)
        if text:
            QApplication.clipboard().setText(text)
            self.placeholder_flash("Copied", 1200)

    def _quote_message(self, card: QFrame) -> None:
        text = self._message_text(card).strip()
        if not text:
            return
        quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
        existing = self.input_field.toPlainText()
        if existing and not existing.endswith("\n"):
            existing += "\n"
        self.input_field.setPlainText(f"{existing}{quoted}\n\n")
        cursor = self.input_field.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.input_field.setTextCursor(cursor)
        self.input_field.setFocus()

    def _resend_message(self, card: QFrame) -> None:
        prompt = getattr(card, "_message_prompt", None)
        if not prompt:
            return
        if not self._can_send_now() or self.agent.is_busy():
            self.placeholder_flash("Send it again when this turn has finished", 2500)
            return
        self._send_prompt(prompt)

    @staticmethod
    def _find_body_label(card: QFrame) -> QLabel | None:
        """Return the last QLabel child of a card built by _create_card —
        that's the body label _create_card adds last."""
        labels = card.findChildren(QLabel)
        return labels[-1] if labels else None

    def _scroll_to_bottom_if_needed(self) -> None:
        """Defer a scroll-to-bottom; no-op if user has scrolled up."""
        if self._at_bottom:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._scroll_to_bottom)
            timer.timeout.connect(timer.deleteLater)
            timer.start(0)

    def _add_widget(self, widget: QWidget) -> None:
        """Add a widget to the chat layout, auto-scrolling only if already at the
        bottom so a user who has scrolled up is not yanked down."""
        self._chat_layout.addWidget(widget)
        # Decide now (before any deferred layout change can flip the flag), then
        # defer the actual scroll so the layout has time to update.
        self._scroll_to_bottom_if_needed()

    # --- Verbose fragments (thinking + tool usage) ---

    def set_verbose_visible(self, visible: bool) -> None:
        """Show or hide thinking and tool-usage fragments in the chat."""
        self._verbose_visible = visible
        for widget in self._verbose_widgets:
            widget.setVisible(visible)
        self._scroll_to_bottom_if_needed()

    def _register_verbose_widget(self, widget: QWidget) -> None:
        """Track a thinking / tool-usage fragment; hide it if verbose is off."""
        self._verbose_widgets.append(widget)
        if not self._verbose_visible:
            widget.hide()

    def _append_user_message(self, message: str, label: str = "You") -> None:
        """Append user message to chat display (attachments shown by name)."""
        colors = self._get_theme_colors()
        text, attached = display_parts(message)
        body = self._escape_html(text)
        if attached:
            names = self._escape_html(", ".join(attached))
            body += ("<br>" if body else "") + f"<i>Attached: {names}</i>"
        card = self._create_card(
            body,
            actions=True,
            accent=colors["user"],
            label=label,
            label_color=colors["user"],
        )
        self._set_message_source(card, text, prompt=message)
        self._add_widget(card)

    def _append_assistant_message(self, message: str) -> None:
        """Append Claude's message to chat display with markdown rendering."""
        from lightfall.claude.markdown import render_markdown

        card = self._create_card(
            render_markdown(message),
            accent="#9c27b0",
            label=self.speaker_name,
            label_color="#9c27b0",
            actions=True,
        )
        self._set_message_source(card, message)
        self._add_widget(card)

    def _append_thinking_message(self, thinking: str) -> None:
        """Append thinking block to chat display."""
        # Thinking blocks usually arrive with a trailing newline (often two);
        # _escape_html turns each "\n" into "<br>", so a bare rstrip() here
        # avoids a stray blank line at the end of the fragment.
        card = self._create_card(
            self._escape_html(thinking.rstrip()),
            label="Thinking", italic=True, small=True,
        )
        self._register_verbose_widget(card)
        self._add_widget(card)

    def _append_system_message(self, message: str) -> QLabel:
        """Append system message as simple italic text."""
        colors = self._get_theme_colors()
        lbl = QLabel()
        lbl.setWordWrap(True)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setText(self._escape_html(message))
        lbl.setStyleSheet(
            f"QLabel {{ color: {colors['system']}; font-style: italic; "
            f"font-size: {scaled_pt(9)}pt; padding: 2px 4px; }}"
        )
        self._add_widget(lbl)
        return lbl

    def _append_error_message(self, message: str) -> None:
        """Append error message to chat display."""
        colors = self._get_theme_colors()
        card = self._create_card(
            f"<b>Error:</b> {self._escape_html(message)}",
            accent=colors["error"],
            label="Error",
            label_color=colors["error"],
        )
        self._add_widget(card)

    def _on_scroll_value_changed(self, value: int) -> None:
        """Track whether user is at the bottom of the scroll area."""
        sb = self._scroll_area.verticalScrollBar()
        self._at_bottom = value >= sb.maximum()

    def _on_scroll_range_changed(self, _min: int, max_val: int) -> None:
        """Auto-scroll to bottom when content grows, if user was at bottom."""
        if self._at_bottom:
            self._scroll_area.verticalScrollBar().setValue(max_val)

    def _scroll_to_bottom(self) -> None:
        """Scroll chat area to bottom."""
        sb = self._scroll_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    @staticmethod
    def _escape_html(text: str) -> str:
        """Escape HTML special characters."""
        return (text
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
                .replace("'", "&#x27;")
                .replace("\n", "<br>"))
