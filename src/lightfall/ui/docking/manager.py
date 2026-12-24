"""DockingManager - Central manager for the docking system.

Uses QMainWindow's native QDockWidget support with a custom icon strip
sidebar for VS Code/PyCharm-like panel navigation.

Architecture:
    LFMainWindow
    └── QHBoxLayout
        ├── IconStripSidebar (custom icon strip)
        └── inner QMainWindow (hosts QDockWidgets + central widget)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QByteArray, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget

from lightfall.ui.docking.icon_sidebar import IconStripSidebar
from lightfall.ui.docking.state import DockingState
from lightfall.ui.docking.widget import PanelDockWidget
from lightfall.ui.panels.base import PanelMetadata, PanelStatus
from lightfall.ui.panels.registry import PanelRegistry
from lightfall.utils.logging import log_time, logger

# Default sizes for side panels (in pixels)
LEFT_PANEL_WIDTH = 350
BOTTOM_PANEL_HEIGHT = 250

if TYPE_CHECKING:
    from lightfall.ui.panels.base import BasePanel


# Map area names to Qt DockWidgetArea
AREA_MAP: dict[str, Qt.DockWidgetArea] = {
    "left": Qt.DockWidgetArea.LeftDockWidgetArea,
    "bottom": Qt.DockWidgetArea.BottomDockWidgetArea,
    "right": Qt.DockWidgetArea.RightDockWidgetArea,
}


def _import_modules(module_names: list[str]) -> None:
    """Import modules by name (background import warming)."""
    import importlib

    from lightfall.utils import startup_timeline

    for name in module_names:
        try:
            with startup_timeline.phase(f"warmup:{name}"):
                importlib.import_module(name)
            logger.debug("Warmed import: {}", name)
        except Exception:
            logger.exception("Import warmup failed for {}", name)


def _coerce_status(status: PanelStatus) -> PanelStatus:
    """Return the member of *this module's* PanelStatus matching ``status``.

    Live-reloading ``lightfall.ui.panels.base`` re-executes the Enum and makes
    a second PanelStatus class; panels built afterwards report members of it,
    which are neither ``is`` nor ``==`` to ours (GlitchTip LIGHTFALL-M). Match
    by value instead; anything unrecognized counts as UNINITIALIZED.
    """
    if isinstance(status, PanelStatus):
        return status
    try:
        return PanelStatus(getattr(status, "value", status))
    except ValueError:
        return PanelStatus.UNINITIALIZED


class DockingManager(QObject):
    """Manages the docking system using native QDockWidget.

    Uses an inner QMainWindow to host QDockWidgets alongside a custom
    icon strip sidebar:
    - Left dock area for primary tools (Bluesky, Devices) — one visible at a time
    - Bottom dock area for auxiliary panels (Claude, Documents) — one visible at a time
    - Central widget for always-visible panels (Logbook)

    Signals:
        panel_added: Emitted when a panel is added (panel_id).
        panel_removed: Emitted when a panel is removed (panel_id).
        panel_focused: Emitted when a panel gains focus (panel_id).
        layout_changed: Emitted when the dock layout changes.
    """

    panel_added = Signal(str)
    panel_removed = Signal(str)
    panel_focused = Signal(str)
    layout_changed = Signal()

    def __init__(self, main_window: QMainWindow, parent: QObject | None = None) -> None:
        """Initialize the docking manager.

        Args:
            main_window: The outer main window.
            parent: Optional parent object.
        """
        super().__init__(parent)
        self._outer_window = main_window
        self._inner_window: QMainWindow | None = None
        self._icon_sidebar: IconStripSidebar | None = None
        self._panel_widgets: dict[str, PanelDockWidget] = {}
        self._panel_areas: dict[str, str] = {}  # panel_id -> "left", "bottom", "center"
        self._state_manager: DockingState | None = None
        self._active_panel_id: str | None = None
        self._central_widget: QWidget | None = None

        # Deferred (lazy) panel tracking
        self._deferred_panels: dict[str, str] = {}  # panel_id -> area
        self._deferred_metadata: dict[str, PanelMetadata] = {}  # panel_id -> metadata

        # Panel status tracking (status exists even for deferred panels)
        self._panel_status: dict[str, PanelStatus] = {}
        self._icon_color_overrides: dict[str, str] = {}

        # Proactive (post-startup) initialization
        self._proactive_init_started = False
        self._proactive_queue: list[str] = []
        self._warmup_thread = None  # QThreadFuture warming heavy imports
        self._warmup_started_early = False  # prewarm_imports() ran before login

        # Panels the user removed from the sidebar (persisted)
        self._removed_panels: set[str] = set()
        # in_default_sidebar=False panels already hidden once (persisted), so
        # a user who restores one from View > Panels keeps it
        self._default_hidden_seen: set[str] = set()

    def initialize(self) -> None:
        """Initialize the docking system.

        Creates:
        - Central widget with horizontal layout
        - IconStripSidebar on the left
        - Inner QMainWindow for hosting dock widgets

        Must be called after the main window is created but before
        adding any panels.
        """
        # Create central widget with horizontal layout
        self._central_widget = QWidget()
        layout = QHBoxLayout(self._central_widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Create icon strip sidebar
        self._icon_sidebar = IconStripSidebar()
        self._icon_sidebar.panel_toggled.connect(self._on_sidebar_panel_toggled)
        self._icon_sidebar.panel_section_changed.connect(self._on_sidebar_section_changed)
        self._icon_sidebar.panel_remove_requested.connect(
            self.remove_panel_from_sidebar
        )
        layout.addWidget(self._icon_sidebar)

        # Create inner QMainWindow (hosts QDockWidgets)
        self._inner_window = QMainWindow()
        self._inner_window.setObjectName("InnerDockWindow")
        self._inner_window.setDockNestingEnabled(True)
        self._inner_window.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._inner_window)

        # Set as outer main window central widget
        self._outer_window.setCentralWidget(self._central_widget)

        # Create state manager (uses inner window for state)
        self._state_manager = DockingState(self._inner_window)

        # Connect to panel registry signals for runtime panel registration
        registry = PanelRegistry.get_instance()
        registry.panel_registered.connect(self._on_panel_registered)
        registry.panel_unregistered.connect(self._on_panel_unregistered)

        # Re-tint status icons when the theme palette changes
        try:
            from lightfall.ui.theme import ThemeManager

            ThemeManager.get_instance().colors_changed.connect(
                self._on_theme_colors_changed
            )
        except Exception:
            logger.debug("ThemeManager unavailable; status tints are static")

        # Load persisted removed-from-sidebar set
        self._removed_panels = self._load_removed_panels()
        self._default_hidden_seen = self._load_settings_set("sidebar/default_hidden_seen")

        logger.info("DockingManager initialized with QDockWidget + icon strip sidebar")

    @property
    def dock_manager(self) -> QMainWindow | None:
        """Get the inner QMainWindow that hosts dock widgets."""
        return self._inner_window

    @property
    def icon_sidebar(self) -> IconStripSidebar | None:
        """Get the icon strip sidebar."""
        return self._icon_sidebar

    def add_panel(
        self,
        panel_id: str,
        panel: BasePanel,
        *,
        area: str | None = None,
        add_sidebar_button: bool = True,
    ) -> PanelDockWidget | None:
        """Add a panel to the docking system.

        Routes panels to appropriate locations based on area:
        - "left" → Left dock area (exclusive, one at a time)
        - "bottom" → Bottom dock area (exclusive, one at a time)
        - "center" → Central widget (always visible)

        Args:
            panel_id: Unique panel identifier.
            panel: The BasePanel instance.
            area: Dock area ("left", "bottom", "center").
                Defaults to panel's default_area metadata.
            add_sidebar_button: Whether to add sidebar button immediately.

        Returns:
            The created PanelDockWidget or None on failure.
        """
        if self._inner_window is None:
            logger.error("DockingManager not initialized")
            return None

        if panel_id in self._panel_widgets:
            widget = self._panel_widgets[panel_id]
            self._show_panel_exclusive(panel_id)
            return widget

        # Determine area from metadata if not specified
        if area is None:
            area = panel.panel_metadata.default_area

        # Store area
        self._panel_areas[panel_id] = area

        if area == "center":
            return self._add_center_panel(panel_id, panel)
        else:
            return self._add_dock_panel(panel_id, panel, area, add_sidebar_button)

    def _add_center_panel(self, panel_id: str, panel: BasePanel) -> PanelDockWidget | None:
        """Add a panel to the center area (no dock widget, just central widget).

        Args:
            panel_id: Panel identifier.
            panel: The BasePanel instance.

        Returns:
            None (center panels don't create PanelDockWidgets).
        """
        if self._inner_window is None:
            return None

        self._inner_window.setCentralWidget(panel)
        # We don't create a PanelDockWidget for center panels
        logger.debug("Set center panel: {}", panel_id)
        self.panel_added.emit(panel_id)
        return None

    def _add_dock_panel(
        self,
        panel_id: str,
        panel: BasePanel,
        area: str,
        add_sidebar_button: bool,
    ) -> PanelDockWidget | None:
        """Add a panel as a QDockWidget.

        Args:
            panel_id: Panel identifier.
            panel: The BasePanel instance.
            area: Dock area ("left" or "bottom").
            add_sidebar_button: Whether to add sidebar button.

        Returns:
            The created PanelDockWidget.
        """
        if self._inner_window is None:
            return None

        # Create dock widget with custom title bar
        widget = PanelDockWidget(panel, use_custom_title_bar=True)
        self._panel_widgets[panel_id] = widget

        # Get Qt dock area
        qt_area = AREA_MAP.get(area, Qt.DockWidgetArea.LeftDockWidgetArea)

        # Set size hints
        if area == "left":
            widget.setMinimumWidth(LEFT_PANEL_WIDTH)
            panel.setMinimumWidth(LEFT_PANEL_WIDTH)
        elif area == "bottom":
            widget.setMinimumHeight(BOTTOM_PANEL_HEIGHT)
            panel.setMinimumHeight(BOTTOM_PANEL_HEIGHT)

        # Add to inner window
        self._inner_window.addDockWidget(qt_area, widget)

        # Initially hidden
        widget.setVisible(False)

        # Add sidebar button
        if add_sidebar_button and self._icon_sidebar and panel_id not in self._removed_panels:
            self._icon_sidebar.add_panel_button(
                panel_id,
                panel.panel_metadata.icon,
                panel.panel_metadata.name,
            )

        # Connect icon changes
        if self._icon_sidebar:
            panel.icon_changed.connect(
                lambda icon_name, color, pid=panel_id: self._on_panel_icon_changed(pid, icon_name, color)
            )

        # Connect panel-driven status changes
        panel.status_changed.connect(
            lambda status, pid=panel_id: self.set_panel_status(pid, status)
        )

        # Connect visibility changes to sync sidebar
        widget.visibilityChanged.connect(
            lambda visible, pid=panel_id: self._on_panel_visibility_changed(pid, visible)
        )

        # The panel instance now exists: mark it loaded unless the panel
        # already chose a status during construction.
        status = _coerce_status(panel.status)
        initial = status if status is not PanelStatus.UNINITIALIZED else PanelStatus.SUCCESS
        self.set_panel_status(panel_id, initial)

        logger.debug("Added panel {} to area {}", panel_id, area)
        self.panel_added.emit(panel_id)
        return widget

    def add_sidebar_stretch(self) -> None:
        """Add stretch to sidebar to separate top and bottom icons."""
        if self._icon_sidebar:
            self._icon_sidebar.add_stretch()

    def add_sidebar_button(self, panel_id: str) -> bool:
        """Add a sidebar button for an existing panel.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if button was added.
        """
        if self._icon_sidebar is None:
            return False

        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return False

        panel = widget.panel
        self._icon_sidebar.add_panel_button(
            panel_id,
            panel.panel_metadata.icon,
            panel.panel_metadata.name,
        )
        return True

    # Deferred (lazy) panel methods

    def register_deferred_panel(
        self,
        panel_id: str,
        metadata: PanelMetadata,
        area: str,
        *,
        add_sidebar_button: bool = True,
    ) -> None:
        """Register a panel for deferred (lazy) instantiation.

        Args:
            panel_id: Panel identifier.
            metadata: Panel metadata.
            area: Dock area ("left", "bottom").
            add_sidebar_button: Whether to add sidebar button immediately.
        """
        if panel_id in self._panel_widgets:
            logger.warning("Panel {} already instantiated", panel_id)
            return

        if panel_id in self._deferred_panels:
            logger.debug("Panel {} already registered as deferred", panel_id)
            return

        self._deferred_panels[panel_id] = area
        self._deferred_metadata[panel_id] = metadata
        self._apply_default_sidebar_visibility(panel_id, metadata)

        if add_sidebar_button and self._icon_sidebar and panel_id not in self._removed_panels:
            self._icon_sidebar.add_panel_button(
                panel_id,
                metadata.icon,
                metadata.name,
            )

        logger.debug("Registered deferred panel {} for area {}", panel_id, area)

    def add_deferred_sidebar_button(self, panel_id: str) -> bool:
        """Add a sidebar button for a deferred panel.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if button was added.
        """
        if self._icon_sidebar is None:
            return False

        if panel_id in self._removed_panels:
            return False

        metadata = self._deferred_metadata.get(panel_id)
        if metadata is None:
            return self.add_sidebar_button(panel_id)

        self._icon_sidebar.add_panel_button(
            panel_id,
            metadata.icon,
            metadata.name,
        )
        return True

    def is_panel_deferred(self, panel_id: str) -> bool:
        """Check if a panel is registered but not yet instantiated."""
        return panel_id in self._deferred_panels

    def _instantiate_deferred_panel(self, panel_id: str) -> BasePanel | None:
        """Instantiate a deferred panel.

        Args:
            panel_id: Panel identifier.

        Returns:
            The panel instance or None.
        """
        if panel_id not in self._deferred_panels:
            return None

        # Serialize against the background import-warmup before importing this
        # panel's module chain on the GUI thread. The warmup thread imports a
        # panel's heavy deps (e.g. lightfall.claude, which pulls in pygments)
        # concurrently; a GUI-thread panel import that shares any submodule
        # (the IPython console panel imports pygments/traitlets/jedi too) can
        # deadlock against it on Python's per-module import lock. Observed on
        # ws5 as a hard post-login hang (MainThread stuck in importlib.acquire
        # under IPythonPanel._setup_ui while the warmup thread imported
        # lightfall.claude). Joining here makes the warmed modules cached before
        # we import, so the two never import the same module concurrently.
        self._await_import_warmup()

        area = self._deferred_panels.pop(panel_id)
        self._deferred_metadata.pop(panel_id, None)

        # Times the full per-panel cost (construction + dock widget +
        # theme reapply); cumulative_key aggregates the startup sweep.
        from lightfall.utils import startup_timeline

        with startup_timeline.phase(f"panel:{panel_id}"), log_time(
            "Panel init:", panel_id, cumulative_key="panel_init"
        ):
            registry = PanelRegistry.get_instance()
            panel = registry.create(panel_id)

            if panel is None:
                logger.error("Failed to instantiate deferred panel: {}", panel_id)
                self.set_panel_status(panel_id, PanelStatus.ERROR)
                return None

            dock_widget = self.add_panel(
                panel_id,
                panel,
                area=area,
                add_sidebar_button=False,
            )

            if dock_widget is None and area != "center":
                logger.error("Failed to add deferred panel to dock: {}", panel_id)
                return None

            # NOTE: no theme reapply here. App-level QSS cascades to
            # widgets created later (verified pixel-identical with and
            # without); the old per-panel apply_to_application() cost
            # 40-100ms per panel for nothing. setup_default_layout()
            # still does one apply after the initial layout exists.

        logger.info("Instantiated deferred panel: {}", panel_id)
        return panel

    def _release_theater(self, panel_id: str) -> None:
        """Collapse theater mode if this panel is currently expanded."""
        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return
        from lightfall.ui.theater.manager import theater_manager

        theater_manager.release(widget.proxy)

    def remove_panel(self, panel_id: str) -> bool:
        """Remove a panel from the docking system.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if panel was removed.
        """
        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return False

        self._release_theater(panel_id)

        # The panel is deleted below, without a closeEvent: run its close hooks
        # now (the Assistant stops its sessions' workers there; deleting a
        # running worker thread aborts the app).
        panel = getattr(widget, "panel", None)
        if panel is not None:
            try:
                panel.run_removal_hooks()
            except Exception:  # noqa: BLE001 - removal must still happen
                logger.exception("Close hooks failed for panel {}", panel_id)

        self._panel_widgets.pop(panel_id)
        self._panel_areas.pop(panel_id, None)
        self._panel_status.pop(panel_id, None)
        self._icon_color_overrides.pop(panel_id, None)

        if self._inner_window:
            self._inner_window.removeDockWidget(widget)
        widget.deleteLater()

        logger.debug("Removed panel {}", panel_id)
        self.panel_removed.emit(panel_id)
        return True

    def get_panel(self, panel_id: str) -> BasePanel | None:
        """Get a panel by ID."""
        widget = self._panel_widgets.get(panel_id)
        if widget:
            return widget.panel
        return None

    def get_dock_widget(self, panel_id: str) -> PanelDockWidget | None:
        """Get a dock widget by panel ID."""
        return self._panel_widgets.get(panel_id)

    def list_panels(self, *, include_deferred: bool = False) -> list[str]:
        """Get list of panel IDs."""
        panels = list(self._panel_widgets.keys())
        if include_deferred:
            panels.extend(self._deferred_panels.keys())
        return panels

    def toggle_panel(self, panel_id: str) -> bool:
        """Toggle panel visibility.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if toggle was successful.
        """
        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return False

        if widget.isVisible():
            widget.setVisible(False)
        else:
            self._show_panel_exclusive(panel_id)

        return True

    def show_panel(self, panel_id: str) -> bool:
        """Show and focus a panel.

        For deferred panels, instantiates them first.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if successful.
        """
        if panel_id in self._deferred_panels:
            panel = self._instantiate_deferred_panel(panel_id)
            if panel is None:
                return False

        return self._show_panel_exclusive(panel_id)

    def hide_panel(self, panel_id: str) -> bool:
        """Hide a panel.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if successful.
        """
        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return False

        self._release_theater(panel_id)
        widget.setVisible(False)
        return True

    def _show_panel_exclusive(self, panel_id: str) -> bool:
        """Show a panel, hiding others in the same area.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if successful.
        """
        widget = self._panel_widgets.get(panel_id)
        if widget is None:
            return False

        panel_area = self._panel_areas.get(panel_id)

        # Collapse theater mode on the target panel before re-showing
        # (prevents showing the "Expanded" placeholder in the dock)
        self._release_theater(panel_id)

        # For side panels, hide others in the same area
        if panel_area in ("left", "bottom"):
            for other_id, other_area in self._panel_areas.items():
                if other_id != panel_id and other_area == panel_area:
                    other_widget = self._panel_widgets.get(other_id)
                    if other_widget and other_widget.isVisible():
                        self._release_theater(other_id)
                        other_widget.setVisible(False)

        # Show the panel
        widget.setVisible(True)
        widget.raise_()

        return True

    def _on_sidebar_panel_toggled(self, panel_id: str, should_show: bool) -> None:
        """Handle sidebar button toggle."""
        if should_show:
            if panel_id in self._deferred_panels:
                panel = self._instantiate_deferred_panel(panel_id)
                if panel is None:
                    if self._icon_sidebar:
                        self._icon_sidebar.set_panel_active(panel_id, False)
                    return
            self._show_panel_exclusive(panel_id)
        else:
            self.hide_panel(panel_id)

    def _on_sidebar_section_changed(self, panel_id: str, new_section: str) -> None:
        """Move a panel to a different dock area when sidebar icon changes section.

        Args:
            panel_id: Panel identifier.
            new_section: Target section ("top" = left dock, "bottom" = bottom dock).
        """
        widget = self._panel_widgets.get(panel_id)
        if widget is None or self._inner_window is None:
            return

        target_area = "left" if new_section == "top" else "bottom"
        current_area = self._panel_areas.get(panel_id)

        if current_area == target_area:
            return

        was_visible = widget.isVisible()

        # Move to new area
        qt_area = AREA_MAP.get(target_area, Qt.DockWidgetArea.LeftDockWidgetArea)
        self._inner_window.removeDockWidget(widget)
        self._inner_window.addDockWidget(qt_area, widget)

        # Update tracking
        self._panel_areas[panel_id] = target_area

        # Restore visibility
        if was_visible:
            self._show_panel_exclusive(panel_id)

        logger.info("Moved panel {} from {} to {}", panel_id, current_area, target_area)

    def _on_panel_visibility_changed(self, panel_id: str, visible: bool) -> None:
        """Handle panel visibility change."""
        if self._icon_sidebar:
            self._icon_sidebar.set_panel_active(panel_id, visible)

    # Panel status

    def get_panel_status(self, panel_id: str) -> PanelStatus:
        """Get the tracked status for a panel (UNINITIALIZED if unknown).

        Args:
            panel_id: Panel identifier.

        Returns:
            Current PanelStatus for the panel.
        """
        return self._panel_status.get(panel_id, PanelStatus.UNINITIALIZED)

    def set_panel_status(self, panel_id: str, status: PanelStatus) -> None:
        """Set a panel's status and re-tint its sidebar icon.

        Args:
            panel_id: Panel identifier.
            status: New status.
        """
        self._panel_status[panel_id] = _coerce_status(status)
        self._refresh_sidebar_icon(panel_id)

    def _status_color(self, status: PanelStatus) -> str:
        """Map a status to a theme color hex string ('' = theme default).

        Args:
            status: The PanelStatus to map.

        Returns:
            Hex color string, or empty string for UNINITIALIZED/unknown.
        """
        if status is PanelStatus.UNINITIALIZED:
            return ""
        try:
            from lightfall.ui.theme import ThemeManager

            colors = ThemeManager.get_instance().colors
        except Exception:
            return ""
        return {
            PanelStatus.SUCCESS: colors.success,
            PanelStatus.WARNING: colors.warning,
            PanelStatus.ERROR: colors.error,
            PanelStatus.INFO: colors.info,
        }.get(status, "")

    def _refresh_sidebar_icon(self, panel_id: str, icon_name: str = "") -> None:
        """Re-apply the icon tint for a panel.

        Precedence: explicit icon color override > status color > theme text.

        Args:
            panel_id: Panel identifier.
            icon_name: Icon name to pass through (empty keeps current icon).
        """
        if self._icon_sidebar is None:
            return
        color = self._icon_color_overrides.get(panel_id) or self._status_color(
            self.get_panel_status(panel_id)
        )
        self._icon_sidebar.update_button_icon(panel_id, icon_name, color)

    def _on_panel_icon_changed(
        self, panel_id: str, icon_name: str, color: str
    ) -> None:
        """Handle BasePanel.icon_changed (manual icon/color updates).

        Args:
            panel_id: Panel identifier.
            icon_name: New icon name (empty keeps current).
            color: Explicit color override (empty clears the override).
        """
        if color:
            self._icon_color_overrides[panel_id] = color
        else:
            self._icon_color_overrides.pop(panel_id, None)
        self._refresh_sidebar_icon(panel_id, icon_name)

    def _on_theme_colors_changed(self) -> None:
        """Re-tint all tracked icons after a theme palette change."""
        for panel_id in set(self._panel_status) | set(self._icon_color_overrides):
            self._refresh_sidebar_icon(panel_id)

    # Proactive initialization

    def start_proactive_init(self) -> None:
        """Proactively instantiate deferred sidebar panels, top to bottom.

        Called once after the main window is shown and plugin loading is
        complete. One panel is instantiated per event-loop slice so the
        UI stays responsive. Panels whose metadata sets
        proactive_init=False are skipped. Dock widgets stay hidden.
        """
        if self._proactive_init_started:
            return
        self._proactive_init_started = True
        if self._icon_sidebar is None:
            return
        self._proactive_queue = [
            pid
            for pid in self._icon_sidebar.ordered_panel_ids()
            if pid in self._deferred_panels
            and self._deferred_metadata[pid].proactive_init
            and pid not in self._removed_panels
        ]
        logger.info(
            "Proactive panel init: {} panels queued", len(self._proactive_queue)
        )
        self._start_import_warmup()
        if self._proactive_queue:
            QTimer.singleShot(0, self._proactive_init_next)

    def prewarm_imports(self, extra: list[str] | tuple[str, ...] = ()) -> None:
        """Start the background import warmup now, before the login dialog.

        Imports every proactive panel's ``warmup_import`` (plus ``extra``)
        while the user is still looking at the login dialog, so the
        post-login panel builds find their heavy modules already cached and
        the GUI thread doesn't stall on them. The usual join discipline
        holds: ``_instantiate_deferred_panel`` awaits this thread before any
        GUI-thread panel import. ``start_proactive_init`` won't start a second
        warmup once this has run.
        """
        if self._warmup_started_early or self._warmup_thread is not None:
            return
        # Deferred panels are registered with this manager only after login,
        # so read the warmup list from the PanelRegistry (filled pre-login by
        # the preloaded panel plugins).
        from lightfall.ui.panels.registry import PanelRegistry

        modules = [
            meta.warmup_import
            for meta in PanelRegistry.get_instance().list_all()
            if meta.warmup_import and meta.proactive_init and meta.id not in self._removed_panels
        ]
        modules = list(dict.fromkeys([*modules, *extra]))
        if not modules:
            return
        from lightfall.utils.threads import QThreadFuture

        self._warmup_started_early = True
        self._warmup_thread = QThreadFuture(
            _import_modules, modules, name="panel-import-warmup"
        )
        self._warmup_thread.start()
        logger.debug("Started early import warmup for {}", modules)

    def _start_import_warmup(self) -> None:
        """Warm queued panels' heavy imports in a background thread.

        Runs while earlier panels initialize on the GUI thread, so a
        panel's import chain (metadata.warmup_import, e.g.
        "lightfall.claude") is already in sys.modules when its slice
        comes up. Python's per-module import lock makes this safe: if
        the GUI thread reaches the same import first, it just does the
        work itself.
        """
        if self._warmup_started_early:
            return  # already warmed (or warming) during the login dialog
        modules = [
            self._deferred_metadata[pid].warmup_import
            for pid in self._proactive_queue
            if self._deferred_metadata[pid].warmup_import
        ]
        if not modules:
            return

        from lightfall.utils.threads import QThreadFuture

        self._warmup_thread = QThreadFuture(
            _import_modules, modules, name="panel-import-warmup"
        )
        self._warmup_thread.start()
        logger.debug("Started import warmup for {}", modules)

    def _await_import_warmup(self) -> None:
        """Block until the background import-warmup thread has finished.

        Called before importing a panel's module chain on the GUI thread, so the
        warmed modules are already in ``sys.modules`` and the two threads never
        import the same submodule concurrently (which can deadlock on Python's
        per-module import lock). Bounded so a stuck warmup can't hang startup;
        the warmup is a best-effort optimization, so timing out just falls back
        to importing inline. Idempotent once joined.
        """
        thread = self._warmup_thread
        if thread is None:
            return
        try:
            if thread.isRunning():
                # 60s is generous even for cold NFS imports; the warmed module
                # (e.g. lightfall.claude) is the same one this panel would
                # import inline anyway, so this isn't extra work, just ordering.
                if not thread.wait(60_000):
                    logger.warning(
                        "Import warmup did not finish within 60s; "
                        "proceeding with inline panel import"
                    )
        except Exception:
            logger.debug("Error awaiting import warmup", exc_info=True)
        finally:
            # One join suffices; drop the handle so later panels skip the wait.
            self._warmup_thread = None

    def _proactive_init_next(self) -> None:
        """Instantiate the next queued panel, then yield to the event loop."""
        # Bail if the docking UI has been torn down (app shutdown can
        # leave a pending singleShot tick behind)
        from lightfall.utils.crash_diagnostics import _is_valid

        if self._inner_window is None or not _is_valid(self._inner_window):
            self._proactive_queue.clear()
            return

        while self._proactive_queue:
            panel_id = self._proactive_queue.pop(0)
            if panel_id not in self._deferred_panels:
                continue  # already instantiated (e.g. user clicked it)
            try:
                panel = self._instantiate_deferred_panel(panel_id)
            except Exception:
                logger.exception("Proactive init failed for {}", panel_id)
                panel = None
            if panel is None:
                self.set_panel_status(panel_id, PanelStatus.ERROR)
            # One panel per slice — chain the rest via the event loop
            QTimer.singleShot(0, self._proactive_init_next)
            return

    # Sidebar removal persistence

    def is_panel_removed_from_sidebar(self, panel_id: str) -> bool:
        """Whether the user has removed this panel from the sidebar.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if the panel has been removed from the sidebar.
        """
        return panel_id in self._removed_panels

    def remove_panel_from_sidebar(self, panel_id: str) -> None:
        """Remove a panel's sidebar button (persisted across restarts).

        Hides the panel if visible. The panel instance (or deferred
        registration) is kept — restore via View > Panels.

        Args:
            panel_id: Panel identifier.
        """
        self.hide_panel(panel_id)
        if self._icon_sidebar:
            self._icon_sidebar.remove_panel_button(panel_id)
        self._removed_panels.add(panel_id)
        self._save_removed_panels()
        logger.info("Removed panel {} from sidebar", panel_id)

    def restore_panel_to_sidebar(self, panel_id: str) -> bool:
        """Clear a panel's removed flag and re-add its sidebar button.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if the panel was removed and has now been restored.
        """
        if panel_id not in self._removed_panels:
            return False
        self._removed_panels.discard(panel_id)
        self._save_removed_panels()

        metadata = self._deferred_metadata.get(panel_id)
        if metadata is None:
            widget = self._panel_widgets.get(panel_id)
            metadata = widget.panel.panel_metadata if widget else None
        if metadata is None or self._icon_sidebar is None:
            logger.warning(
                "Restored sidebar flag for {} but no metadata for a button",
                panel_id,
            )
            return True

        area = self._panel_areas.get(panel_id) or self._deferred_panels.get(
            panel_id, metadata.default_area
        )
        section = "top" if area == "left" else "bottom"
        self._icon_sidebar.insert_panel_button_sorted(
            panel_id,
            metadata.icon,
            metadata.name,
            metadata.sidebar_order,
            section,
        )
        # Re-apply current status tint to the fresh button
        self._refresh_sidebar_icon(panel_id)
        logger.info("Restored panel {} to sidebar", panel_id)
        return True

    def _load_removed_panels(self) -> set[str]:
        """Load the persisted removed-panel set from QSettings.

        Returns:
            Set of removed panel IDs.
        """
        return self._load_settings_set("sidebar/removed_panels")

    @staticmethod
    def _load_settings_set(key: str) -> set[str]:
        """Load a persisted string set from QSettings."""
        settings = QSettings("ALS", "NCS")
        value = settings.value(key, [])
        if isinstance(value, str):
            # QSettings round-trips single-element lists as a plain string
            value = [value]
        return set(value or [])

    def _save_removed_panels(self) -> None:
        """Persist the removed-panel set to QSettings."""
        settings = QSettings("ALS", "NCS")
        settings.setValue("sidebar/removed_panels", sorted(self._removed_panels))

    def _apply_default_sidebar_visibility(
        self, panel_id: str, metadata: PanelMetadata
    ) -> None:
        """Start an ``in_default_sidebar=False`` panel off the sidebar.

        Applied once per panel per installation: the panel is added to the
        removed set (exactly as if the user removed it), so View > Panels
        restores it and that choice then sticks.
        """
        if metadata.in_default_sidebar or panel_id in self._default_hidden_seen:
            return
        self._default_hidden_seen.add(panel_id)
        self._removed_panels.add(panel_id)
        self._save_removed_panels()
        QSettings("ALS", "NCS").setValue(
            "sidebar/default_hidden_seen", sorted(self._default_hidden_seen)
        )

    # Runtime panel registration handlers

    def _on_panel_registered(self, panel_id: str, metadata: PanelMetadata) -> None:
        """Handle runtime panel registration from PanelRegistry."""
        if panel_id in self._panel_widgets or panel_id in self._deferred_panels:
            return

        if metadata.default_area == "center":
            return

        section = "top" if metadata.default_area == "left" else "bottom"

        self._deferred_panels[panel_id] = metadata.default_area
        self._deferred_metadata[panel_id] = metadata
        self._apply_default_sidebar_visibility(panel_id, metadata)

        if self._icon_sidebar and panel_id not in self._removed_panels:
            self._icon_sidebar.insert_panel_button_sorted(
                panel_id,
                metadata.icon,
                metadata.name,
                metadata.sidebar_order,
                section,
            )

        logger.debug("Auto-registered runtime panel: {}", panel_id)

    def _on_panel_unregistered(self, panel_id: str) -> None:
        """Handle panel unregistration from PanelRegistry."""
        self._deferred_panels.pop(panel_id, None)
        self._deferred_metadata.pop(panel_id, None)

        if self._icon_sidebar:
            self._icon_sidebar.remove_panel_button(panel_id)

        if panel_id in self._panel_widgets:
            self.remove_panel(panel_id)

        logger.debug("Removed unregistered panel: {}", panel_id)

    # State persistence

    def save_state(self, settings: QSettings | None = None) -> QByteArray:
        """Save the current docking layout state."""
        if self._state_manager is None:
            return QByteArray()
        return self._state_manager.save(settings)

    def restore_state(self, settings: QSettings | None = None) -> bool:
        """Restore docking layout state."""
        if self._state_manager is None:
            return False
        return self._state_manager.restore(settings)

    def has_saved_state(self, settings: QSettings | None = None) -> bool:
        """Check whether a saved docking state exists in settings."""
        if self._state_manager is None:
            return False
        return self._state_manager.has_saved_state(settings)

    def clear_state(self, settings: QSettings | None = None) -> None:
        """Clear saved docking state."""
        if self._state_manager:
            self._state_manager.clear(settings)

    # Introspection

    def get_introspection_data(self) -> dict[str, Any]:
        """Get introspection data for MCP tools."""
        panels_data = []
        for panel_id, widget in self._panel_widgets.items():
            panel_info = {
                "id": panel_id,
                "title": widget.windowTitle(),
                "visible": widget.isVisible(),
                "floating": widget.isFloating(),
                "focused": panel_id == self._active_panel_id,
                "area": self._panel_areas.get(panel_id, "unknown"),
                "deferred": False,
            }
            panels_data.append(panel_info)

        for panel_id, area in self._deferred_panels.items():
            metadata = self._deferred_metadata.get(panel_id)
            panel_info = {
                "id": panel_id,
                "title": metadata.name if metadata else panel_id,
                "visible": False,
                "floating": False,
                "focused": False,
                "area": area,
                "deferred": True,
            }
            panels_data.append(panel_info)

        areas: dict[str, list[str]] = {"left": [], "bottom": [], "center": []}
        for panel_id, area in self._panel_areas.items():
            if area in areas:
                areas[area].append(panel_id)
        for panel_id, area in self._deferred_panels.items():
            if area in areas:
                areas[area].append(panel_id)

        return {
            "panels": panels_data,
            "active_panel": self._active_panel_id,
            "areas": areas,
            "architecture": "qdockwidget_icon_sidebar",
            "deferred_count": len(self._deferred_panels),
        }
