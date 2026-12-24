"""Main window for the Lightfall application.

Provides the primary application window with:
- Dock-based panel system
- Menu bar with RunEngine control
- Status bar with auth and connection status
- Theme management
- Window state persistence
"""

from __future__ import annotations

import sys
from datetime import UTC
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QStatusBar,
    QWidget,
)

from lightfall.auth.session import AuthState, SessionManager
from lightfall.ui.content_clashes import ClashNotifier
from lightfall.ui.docking import DockingManager
from lightfall.ui.panels.base import BasePanel
from lightfall.ui.panels.registry import PanelRegistry
from lightfall.ui.preferences import PreferencesDialog, PreferencesManager
from lightfall.ui.statusbar import StatusBarManager
from lightfall.ui.theme import Theme, ThemeManager
from lightfall.ui.widgets.profile_avatar import ProfileAvatarWidget
from lightfall.ui.widgets.runengine_control import RunEngineControlWidget
from lightfall.utils.logging import logger

if TYPE_CHECKING:
    from lightfall.config import ConfigManager


class LFMainWindow(QMainWindow):
    """
    Main application window for Lightfall.

    LFMainWindow provides:
    - Menu bar with standard and custom menus
    - Toolbar with common actions
    - Dock widget system for panels
    - Status bar with user, auth state, and connection info
    - Theme switching support
    - Window state persistence

    Signals:
        panel_activated: Emitted when a panel becomes active.
        about_to_close: Emitted when window is about to close.

    Example:
        >>> window = LFMainWindow()
        >>> window.show()
    """

    panel_activated = Signal(str)  # panel_id
    about_to_close = Signal()
    #: The close is really happening: no panel vetoed it, and the status bar
    #: plugins are still alive. Connect quit-time prompts here.
    close_confirmed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """Initialize the main window.

        Args:
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._config_manager: ConfigManager | None = None
        self._docking_manager: DockingManager | None = None
        self._default_layout_applied: bool = False
        self._default_layout_built: bool = False
        self._layout_finalized: bool = False
        self._initial_show_done: bool = False
        self._window_shown: bool = False
        self._plugins_loaded: bool = False
        self._statusbar_manager: StatusBarManager | None = None
        self._session_stripe: QFrame | None = None

        # Get manager instances
        self._session_manager = SessionManager.get_instance()
        self._theme_manager = ThemeManager.get_instance()
        self._prefs_manager = PreferencesManager.get_instance()
        self._panel_registry = PanelRegistry.get_instance()
        self._content_sync = self._build_content_sync()
        self._clash_notifier = ClashNotifier(self)

        # Setup UI
        self._setup_window()
        self._setup_menus()
        self._setup_statusbar()
        self._setup_central_widget()

        # Connect signals
        self._connect_signals()

        # Apply initial theme
        self._apply_theme()

        logger.info("Main window initialized")

    def _setup_window(self) -> None:
        """Configure window properties."""
        from lightfall.devices.backend_types.session import current_session_mode

        mode = current_session_mode()
        self.setWindowTitle(f"Lightfall — {mode.label}" if mode else "Lightfall")
        if mode is not None:
            # A thin line in the theme's warning color along the top edge says
            # "this session is in a special mode" without getting in the way.
            self._session_stripe = QFrame(self)
            self._session_stripe.setObjectName("sessionModeStripe")
            self._session_stripe.setFixedHeight(2)
            self._session_stripe.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._style_session_stripe()
            ThemeManager.get_instance().colors_changed.connect(self._style_session_stripe)
        self.setMinimumSize(1024, 768)

        # Enable dock nesting and tabbing
        self.setDockNestingEnabled(True)

        # Set object name for state saving
        self.setObjectName("LFMainWindow")

    def _setup_menus(self) -> None:
        """Create the menu bar."""
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("&File")

        # Settings action (moved from Tools > Preferences)
        settings_action = QAction("&Settings...", self)
        settings_action.setShortcut("Ctrl+,")
        settings_action.triggered.connect(self._on_preferences)
        file_menu.addAction(settings_action)

        file_menu.addSeparator()

        # Exit action
        exit_action = QAction("E&xit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # View menu
        view_menu = menubar.addMenu("&View")

        # Panels submenu. Construct it from Python rather than with
        # addMenu("Panels"): QAction.menu() makes the menu's wrapper a child
        # of the action's wrapper, so code that walks the menu bar with
        # throwaway action wrappers (the agent UI surface snapshot) would
        # invalidate a C++-created menu's wrapper while the menu still exists
        # (GlitchTip LIGHTFALL-N). A Python-constructed QMenu's wrapper stays
        # valid until the C++ object is really destroyed.
        self._panels_menu = QMenu("Panels", view_menu)
        view_menu.addMenu(self._panels_menu)
        self._update_panels_menu()

        # Beamline menu
        beamline_menu = menubar.addMenu("&Beamline")

        request_unlock_action = QAction("&Request Unlock...", self)
        request_unlock_action.triggered.connect(self._on_request_unlock)
        beamline_menu.addAction(request_unlock_action)

        # User menu
        user_menu = menubar.addMenu("&User")

        # Login action
        self._login_action = QAction("&Login...", self)
        self._login_action.triggered.connect(self._on_login)
        user_menu.addAction(self._login_action)

        # Logout action
        self._logout_action = QAction("Log&out", self)
        self._logout_action.triggered.connect(self._on_logout)
        self._logout_action.setEnabled(False)  # Disabled until logged in
        user_menu.addAction(self._logout_action)

        user_menu.addSeparator()

        # User info (disabled, just shows current user)
        self._user_info_action = QAction("Guest", self)
        self._user_info_action.setEnabled(False)
        user_menu.addAction(self._user_info_action)

        # Help menu
        help_menu = menubar.addMenu("&Help")

        # Welcome Tutorial action
        tutorial_action = QAction("&Welcome Tutorial", self)
        tutorial_action.triggered.connect(self._on_welcome_tutorial)
        help_menu.addAction(tutorial_action)

        # Setup wizard (first-run setup; can be re-run at any time)
        setup_action = QAction("Setup &wizard…", self)
        setup_action.triggered.connect(self._on_setup_wizard)
        help_menu.addAction(setup_action)

        help_menu.addSeparator()

        # Report Bug action
        report_bug_action = QAction("&Report Bug...", self)
        report_bug_action.triggered.connect(self._on_report_bug)
        help_menu.addAction(report_bug_action)

        help_menu.addSeparator()

        # About action
        about_action = QAction("&About Lightfall", self)
        about_action.triggered.connect(self._on_about)
        help_menu.addAction(about_action)

        # Stories: run a story file in this window (lightfall.stories, live runs).
        try:
            from lightfall.stories.ui.menu import install as install_stories_menu

            self._stories_menu = install_stories_menu(self)
        except Exception:  # noqa: BLE001 - optional; never block the window
            logger.exception("Stories menu unavailable")

        # Compose the menubar-corner: [RunEngine controls | profile avatar].
        # Parent corner to the menubar up-front so PySide6 ownership tracks
        # correctly: setCornerWidget alone doesn't always transfer ownership
        # from "Python-owned" to "Qt-owned", and the local `corner` going out
        # of scope at the end of this method would otherwise destroy the C++
        # object (and its children, including the SpinnerIndicator QTimer).
        corner = QWidget(menubar)
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        corner_layout.setSpacing(8)
        self._re_control = RunEngineControlWidget()
        self._profile_avatar = ProfileAvatarWidget()
        self._profile_avatar.clicked.connect(self._on_preferences)
        corner_layout.addWidget(self._re_control)
        corner_layout.addWidget(self._profile_avatar)
        menubar.setCornerWidget(corner, Qt.Corner.TopRightCorner)

    def set_engine(self, engine) -> None:
        """Connect the Engine to the menubar control widget.

        Args:
            engine: The Engine instance.
        """
        self._re_control.set_engine(engine)
        logger.info("Connected Engine to menubar control")

    def set_run_engine(self, re) -> None:
        """Connect the Engine to the menubar control widget.

        Deprecated: Use set_engine() instead.

        Args:
            re: The Engine instance.
        """
        self.set_engine(re)

    def _setup_statusbar(self) -> None:
        """Create the status bar with plugin-based indicators."""
        statusbar = QStatusBar()
        self.setStatusBar(statusbar)

        # Create and initialize status bar manager
        self._statusbar_manager = StatusBarManager(statusbar, self)
        self._statusbar_manager.load_plugins()

        # Set visibility from preferences
        statusbar.setVisible(self._prefs_manager.show_statusbar)

    def _setup_central_widget(self) -> None:
        """Setup the central widget area with advanced docking."""
        # Initialize the docking manager (replaces QDockWidget system)
        # Parent the manager to this window so it dies with the widgets it drives.
        # Unparented, the ServiceRegistry reference kept it alive past the window,
        # still subscribed to the PanelRegistry singleton: the next panel
        # registration then hit its deleted IconStripSidebar.
        self._docking_manager = DockingManager(self, parent=self)
        self._docking_manager.initialize()

        # Register with service registry so other components can access it
        from lightfall.core.services import ServiceRegistry
        ServiceRegistry.get_instance().register_instance(
            DockingManager, self._docking_manager, replace=True,
        )

        # Connect docking signals
        self._docking_manager.panel_focused.connect(self._on_panel_focused)

    def _connect_signals(self) -> None:
        """Connect to manager signals."""
        # Session signals (for panels menu updates)
        self._session_manager.state_changed.connect(self._on_auth_state_changed)
        self._session_manager.user_changed.connect(self._on_user_changed)
        self._session_manager.session_resumed.connect(self._on_session_resumed)
        self._session_manager.session_expiring.connect(self._on_session_expiring)
        self._session_manager.service_key_expiring.connect(self._on_service_key_expiring)
        self._session_manager.service_key_expired.connect(self._on_service_key_expired)

        # Theme signals
        self._theme_manager.theme_changed.connect(self._on_theme_changed)

        # Preferences signals
        self._prefs_manager.subscribe("theme", self._on_pref_theme_changed)

        # Panel registry signals (for View > Panels menu updates)
        self._panel_registry.panel_registered.connect(self._on_panel_registered)
        self._panel_registry.panel_unregistered.connect(self._on_panel_unregistered)

    def set_config_manager(self, config_manager: ConfigManager) -> None:
        """Set the config manager for the window.

        Args:
            config_manager: ConfigManager instance.
        """
        self._config_manager = config_manager
        self._prefs_manager.set_config_manager(config_manager)

        # Theme is applied by AppearanceSettingsPlugin.on_loaded() (preload)
        # which reads preferences.theme via PreferencesManager.
        # Do NOT re-apply here — the old code read a different key (ui.theme)
        # and clobbered the correct theme with the wrong default.

    # Panel management

    def add_panel(
        self,
        panel_id: str,
        area: str | None = None,
        *,
        add_sidebar_button: bool = True,
    ) -> BasePanel | None:
        """Add a panel to the window.

        Panels are routed based on their area:
        - "left" → Left dock area with sidebar icon (exclusive)
        - "bottom" → Bottom dock area with sidebar icon (exclusive)
        - "center" → Center dock area, always visible

        If the panel is registered as deferred, it will be instantiated first.

        Args:
            panel_id: Panel identifier.
            area: Dock area ("left", "bottom", "center").
                Defaults to panel's default_area metadata.
            add_sidebar_button: Whether to add sidebar button immediately.
                Set False to control sidebar icon order separately.

        Returns:
            The panel instance or None if failed.
        """
        if self._docking_manager is None:
            logger.error("Docking manager not initialized")
            return None

        # If the user previously removed this panel from the sidebar,
        # opening it via View > Panels restores the button.
        self._docking_manager.restore_panel_to_sidebar(panel_id)

        # Check if already open
        existing = self._docking_manager.get_panel(panel_id)
        if existing is not None:
            self._docking_manager.show_panel(panel_id)
            return existing

        # Check if deferred - instantiate via docking manager
        if self._docking_manager.is_panel_deferred(panel_id):
            panel = self._docking_manager._instantiate_deferred_panel(panel_id)
            if panel is not None:
                self._docking_manager.show_panel(panel_id)
            return panel

        # Create panel
        panel = self._panel_registry.create(panel_id)
        if panel is None:
            logger.warning("Failed to create panel: {}", panel_id)
            return None

        # Check permission
        if not panel.check_access(self._session_manager.current_user):
            logger.warning(
                "User lacks permission for panel: {}", panel_id
            )
            return None

        # Add via docking manager
        dock_widget = self._docking_manager.add_panel(
            panel_id, panel, area=area, add_sidebar_button=add_sidebar_button
        )

        if dock_widget is None:
            logger.warning("Failed to add panel to docking system: {}", panel_id)
            return None

        logger.debug("Added panel to window: {}", panel_id)
        return panel

    def register_deferred_panel(
        self,
        panel_id: str,
        area: str | None = None,
        *,
        add_sidebar_button: bool = True,
    ) -> bool:
        """Register a panel for deferred (lazy) instantiation.

        The panel will not be created until the user clicks its sidebar
        button or explicitly requests it via add_panel(). This improves
        startup time by avoiding instantiation of hidden panels.

        Args:
            panel_id: Panel identifier.
            area: Dock area ("left", "bottom"). Defaults to panel's default_area.
            add_sidebar_button: Whether to add sidebar button immediately.
                Set False to control icon order via docking_manager.add_deferred_sidebar_button().

        Returns:
            True if panel was registered for deferred loading.
        """
        if self._docking_manager is None:
            logger.error("Docking manager not initialized")
            return False

        # Get metadata without creating the panel
        metadata = self._panel_registry.get_metadata(panel_id)
        if metadata is None:
            logger.warning("Unknown panel type: {}", panel_id)
            return False

        # Use metadata's default_area if not specified
        if area is None:
            area = metadata.default_area

        # Register with docking manager
        self._docking_manager.register_deferred_panel(
            panel_id,
            metadata,
            area,
            add_sidebar_button=add_sidebar_button,
        )

        logger.debug("Registered deferred panel: {}", panel_id)
        return True

    def setup_default_layout(self) -> None:
        """Setup the default panel layout with icon strip sidebar.

        Uses lazy (deferred) loading for side panels to improve startup time.
        Panels are not instantiated until the user clicks their sidebar icon.

        Layout is now data-driven: panels are included based on their
        `default_area` metadata field and sorted by `sidebar_order`.

        - Left area panels → Sidebar top section (dock to left)
        - Center panels → Always visible, eager load
        - Bottom area panels → Sidebar bottom section (dock to bottom)

        When a saved layout exists (window geometry or docking state), it is
        left intact so showEvent() can restore it on top of the panels
        registered here. Only on first run (no saved layout) is any stale
        partial state cleared and showEvent() restoration suppressed.
        """
        from PySide6.QtCore import QSettings
        settings = QSettings("ALS", "NCS")
        has_saved_layout = settings.value("mainwindow/geometry") is not None or (
            self._docking_manager is not None
            and self._docking_manager.has_saved_state(settings)
        )

        if not has_saved_layout:
            # First run: clear stale partial state so the default layout
            # applies cleanly.
            settings.remove("mainwindow/geometry")
            settings.remove("mainwindow/state")
            if self._docking_manager:
                self._docking_manager.clear_state(settings)

        # Get current user for permission filtering
        user = self._session_manager.current_user

        # === Center panels: eager load (always visible) ===
        center_panels = self._panel_registry.list_by_area("center", user)
        for panel_id in center_panels:
            self.add_panel(panel_id)

        # === Data-driven panel lists from registry metadata ===
        # Panels are filtered by default_area and sorted by sidebar_order
        left_panels = self._panel_registry.list_by_area("left", user)
        bottom_panels = self._panel_registry.list_by_area("bottom", user)

        # === Register deferred panels (no instantiation) ===
        # Register WITHOUT sidebar buttons - we control icon order separately
        # Track which panels were successfully registered
        registered_left = []
        for panel_id in left_panels:
            if self.register_deferred_panel(panel_id, area="left", add_sidebar_button=False):
                registered_left.append(panel_id)

        registered_bottom = []
        for panel_id in bottom_panels:
            if self.register_deferred_panel(panel_id, area="bottom", add_sidebar_button=False):
                registered_bottom.append(panel_id)

        # === Sidebar Icon Order ===
        if self._docking_manager:
            # Top icons (left area panels) - only for successfully registered panels
            for panel_id in registered_left:
                self._docking_manager.add_deferred_sidebar_button(panel_id)

            # Add stretch to separate top and bottom icons
            self._docking_manager.add_sidebar_stretch()

            # Bottom icons (bottom area panels) - only for successfully registered panels
            for panel_id in registered_bottom:
                self._docking_manager.add_deferred_sidebar_button(panel_id)

        # Suppress showEvent() restoration only when there is nothing to
        # restore; with a saved layout, showEvent() restores it.
        self._default_layout_applied = not has_saved_layout
        logger.info("Applied default panel layout with {} deferred panels{}",
                    len(registered_left) + len(registered_bottom),
                    " (saved layout will be restored on show)" if has_saved_layout else "")

        # Re-apply theme now that dock widgets exist.
        # The initial apply_to_application() runs before panels are created,
        # so child selectors (QDockWidget > QWidget, etc.) don't bind.
        self._apply_theme()

    def remove_panel(self, panel_id: str) -> bool:
        """Remove a panel from the window.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if panel was removed.
        """
        if self._docking_manager is None:
            return False

        return self._docking_manager.remove_panel(panel_id)

    def get_panel(self, panel_id: str) -> BasePanel | None:
        """Get a panel by ID.

        Args:
            panel_id: Panel identifier.

        Returns:
            The panel instance or None.
        """
        if self._docking_manager is None:
            return None
        return self._docking_manager.get_panel(panel_id)

    def list_open_panels(self) -> list[str]:
        """Get list of open panel IDs.

        Returns:
            List of panel identifiers.
        """
        if self._docking_manager is None:
            return []
        return self._docking_manager.list_panels()

    def activate_panel(self, panel_id: str) -> bool:
        """Activate (focus) a panel.

        Args:
            panel_id: Panel identifier.

        Returns:
            True if panel was activated.
        """
        if self._docking_manager is None:
            return False

        return self._docking_manager.show_panel(panel_id)

    def toggle_panel(self, panel_id: str) -> bool:
        """Toggle panel visibility (PyCharm-like behavior).

        Click active panel icon → hide it
        Click inactive panel icon → show and focus it

        Args:
            panel_id: Panel identifier.

        Returns:
            True if toggle was successful.
        """
        if self._docking_manager is None:
            return False

        return self._docking_manager.toggle_panel(panel_id)

    # Menu updates

    def _update_panels_menu(self) -> None:
        """Update the panels submenu."""
        # clear() drops the actions but not the category QMenus it created
        # (they're children of _panels_menu), so they'd pile up per rebuild.
        for child in self._panels_menu.findChildren(QMenu):
            child.deleteLater()
        self._panels_menu.clear()

        # Already in menu order (category order, then menu_order/name)
        by_category = self._panel_registry.list_by_category(
            self._session_manager.current_user
        )

        for category in by_category:
            if len(by_category) > 1:
                cat_menu = self._panels_menu.addMenu(category)
            else:
                cat_menu = self._panels_menu

            for meta in by_category[category]:
                action = QAction(meta.name, self)
                action.setToolTip(meta.description)
                action.triggered.connect(
                    lambda checked, pid=meta.id: self.add_panel(pid)
                )
                cat_menu.addAction(action)

    # Theme handling

    def _style_session_stripe(self) -> None:
        if self._session_stripe is not None:
            color = ThemeManager.get_instance().colors.warning
            self._session_stripe.setStyleSheet(f"background: {color}; border: none;")

    def _place_session_stripe(self) -> None:
        if self._session_stripe is not None:
            top = self.menuBar().geometry().bottom() + 1 if self.menuBar() else 0
            self._session_stripe.setGeometry(0, top, self.width(), 2)
            self._session_stripe.raise_()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._place_session_stripe()

    def _apply_theme(self) -> None:
        """Apply current theme to the window."""
        self._theme_manager.apply_to_application()
        self._style_session_stripe()

        # Push the same theme into pyqtgraph: globals (background, foreground,
        # axis/tick/grid colors) via setConfigOption, and live themed items
        # (PlotDataItem / ScatterPlotItem / InfiniteLine from
        # lightfall.visualization.pg) via the wrapper's retheme_all().
        from lightfall.visualization import pg as themed_pg
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        apply_pyqtgraph_theme(
            is_dark=self._theme_manager.is_dark, theme_colors=self._theme_manager.colors
        )
        themed_pg.retheme_all()

    def _set_theme(self, theme: Theme, *, save_preference: bool = True) -> None:
        """Set the application theme.

        Args:
            theme: Theme to apply.
            save_preference: If True, persist the theme to preferences.
                Set to False when called from a preference subscription handler
                to avoid infinite recursion.
        """
        self._theme_manager.set_theme(theme)
        if save_preference:
            self._prefs_manager.theme = theme.value

    # Signal handlers

    def _force_window_to_front(self) -> None:
        """Force the window to the foreground, even on Windows.

        On Windows, apps cannot normally steal focus from another application
        (like a browser after OAuth flow). This method uses multiple techniques
        to reliably bring the window to the front:
        1. Ensure window is not minimized
        2. Temporarily use WindowStaysOnTopHint to force visibility
        3. Remove the hint after a brief delay so window behaves normally
        4. Call all standard activation methods
        """
        # Ensure not minimized and visible
        self.showNormal()

        # On Windows, temporarily set stay-on-top to force visibility
        if sys.platform == "win32":
            # Get current flags and add stay-on-top
            flags = self.windowFlags()
            self.setWindowFlags(flags | Qt.WindowStaysOnTopHint)
            self.show()  # Required after setWindowFlags

            # Remove the hint after a short delay
            def remove_stay_on_top() -> None:
                self.setWindowFlags(flags)
                self.show()  # Required after setWindowFlags
                self.activateWindow()

            QTimer.singleShot(100, remove_stay_on_top)
        else:
            self.show()

        # Standard activation
        self.raise_()
        self.activateWindow()
        QApplication.setActiveWindow(self)

    @Slot(AuthState, AuthState)
    def _on_auth_state_changed(
        self, new_state: AuthState, old_state: AuthState
    ) -> None:
        """Handle auth state change."""
        self._update_panels_menu()  # Permissions may have changed

        # Raise the window when login completes (user returns from browser)
        if new_state == AuthState.AUTHENTICATED:
            # Resolve scoped preferences now, not at user_changed: this slot is connected
            # before main arms the post-login plugin wave on the same signal, so the wave
            # reads plugins.enabled through the user's scopes (from last session's cache
            # until the fetch lands). Same user again at user_changed: a refresh only.
            self._update_scoped_preferences(self._session_manager.current_user)
            self._force_window_to_front()
        if AuthState.EXPIRED in (new_state, old_state):
            # No user_changed on expiry or resume: the user is the same.
            self._update_user_menu(self._session_manager.current_user)

    @Slot(object)
    def _on_session_resumed(self, user: Any) -> None:
        """The signed-in user logged in again: refresh, don't reset."""
        self._update_panels_menu()
        self._update_user_menu(user)
        self._show_login_notification(user)
        self._update_scoped_preferences(user)

    @Slot(object)
    def _on_session_expiring(self, expires_at: Any) -> None:
        from lightfall.ui.toast import ToastManager

        deadline = self._session_manager.relogin_deadline
        if deadline is not None and expires_at >= deadline:
            ToastManager.get_instance().warning(
                "Log in again soon",
                f"Your session ends at {self._format_expiry(expires_at)} "
                f"({self._format_time_remaining(expires_at)}) so that access to Tiled, "
                "the logbook and CSM can be renewed before it runs out. Log in again "
                "(User > Login) any time before then.",
                duration=30000,
            )
            return
        ToastManager.get_instance().warning(
            "Session ending: no activity",
            f"Your session ends at {self._format_expiry(expires_at)} "
            f"({self._format_time_remaining(expires_at)}) unless you click or type "
            "in Lightfall. Running work is not affected either way.",
            duration=30000,
        )

    @Slot(object)
    def _on_user_changed(self, user: Any) -> None:
        """Handle user change."""
        self._update_panels_menu()  # Available panels may change
        self._update_user_menu(user)

        # Show login toast if user logged in (not anonymous)
        if hasattr(user, "username") and user.username != "anonymous":
            self._show_login_notification(user)
            self._maybe_suggest_tutorial()
            # Pull user-portable preferences (e.g. profile_image_id) so the
            # avatar and any open dialogs render the user's saved values.
            self._prefs_manager.refresh_user_portable_keys()
        self._update_scoped_preferences(user)

    def _update_scoped_preferences(self, user: Any) -> None:
        """Resolve preferences through scoped settings while a user is logged in."""
        prefs = self._prefs_manager
        logged_in = getattr(user, "username", "anonymous") != "anonymous"
        if (not logged_in or not prefs.get("logbook_enabled", True)
                or prefs.get("logbook_offline_only", False)):
            prefs.deactivate_scopes()
            if self._content_sync is not None:
                self._content_sync.stop()
            return
        from lightfall.scopes.site import get_site_bind

        prefs.activate_scopes(user.username, get_site_bind())
        # Same user again keeps the chain, so scopes_changed won't fire: sync at login anyway.
        if self._content_sync is not None and prefs.scope_info.mode == "server":
            self._content_sync.refresh()

    def _on_content_synced(self, result: Any) -> None:
        """Agents refresh live when a sync changed them."""
        if "agent" not in result.changed_types:
            return
        try:
            from lightfall.agents.registry import AgentSpecRegistry
            from lightfall.content.sources import default_synced_items

            AgentSpecRegistry.get_instance().set_synced(default_synced_items("agent"))
        except Exception as e:
            logger.warning("Could not refresh synced agents: {}", e)

    def _build_content_sync(self) -> Any:
        """This machine's copy of scoped content, kept current while scopes are live."""
        import os

        if os.environ.get("LIGHTFALL_SCOPES_DISABLED") == "1":
            return None
        try:
            from lightfall.content.service import ContentSync
            from lightfall.content.store import ContentStore, default_content_dir
            from lightfall.scopes.client import ScopesClient
            from lightfall.scopes.site import get_site_bind

            sync = ContentSync(client=ScopesClient(), store=ContentStore(default_content_dir()),
                               bind=get_site_bind)
            self._prefs_manager.scopes_changed.connect(sync.follow)
            sync.synced.connect(self._on_content_synced)
            from lightfall.core.services import ServiceRegistry

            # Publish/retract/restore (lightfall.content.actions) refresh it after a write.
            ServiceRegistry.get_instance().register_instance(ContentSync, sync, replace=True)
        except Exception as e:
            logger.warning("Scoped content sync unavailable: {}", e)
            return None
        return sync

    @Slot(str, object)
    def _on_service_key_expiring(self, service: str, expires_at: Any) -> None:
        from lightfall.ui.toast import ToastManager

        ToastManager.get_instance().warning(
            "Session key expiring",
            f"Your {_service_label(service)} access expires at "
            f"{self._format_expiry(expires_at)}. Sign in again before then to keep it.",
        )

    @Slot(str, object)
    def _on_service_key_expired(self, service: str, expires_at: Any) -> None:
        from lightfall.ui.toast import ToastManager

        ToastManager.get_instance().error(
            "Session key expired",
            f"Your {_service_label(service)} session key expired at "
            f"{self._format_expiry(expires_at)}. Sign in to Lightfall again.",
        )

    def _show_login_notification(self, user: Any) -> None:
        """Show toast with session expiry info.

        Args:
            user: The logged-in User object.
        """
        from datetime import datetime

        from lightfall.ui.toast import ToastManager

        # Check if user has expiry info
        if not hasattr(user, "expires_at") or user.expires_at is None:
            return

        # Calculate remaining time
        now = datetime.now(UTC)
        remaining_seconds = (user.expires_at - now).total_seconds()
        logger.debug(
            "Session info: expires_at={}, now={}, remaining={}s",
            user.expires_at,
            now,
            remaining_seconds,
        )

        # Format expiry time
        expires_text = self._format_expiry(user.expires_at)
        duration_text = self._format_time_remaining(user.expires_at)

        toast_manager = ToastManager.get_instance()
        toast_manager.info(
            "Logged In",
            f"Session ends after {duration_text.removeprefix('in ')} without keyboard "
            f"or mouse input (now {expires_text})",
            duration=8000,
        )

    def _format_expiry(self, expires_at: Any) -> str:
        """Format expiry time for display.

        Args:
            expires_at: Expiry datetime.

        Returns:
            Formatted time string like "3:00 PM".
        """
        local_time = expires_at.astimezone()
        return local_time.strftime("%I:%M %p").lstrip("0")

    def _format_time_remaining(self, expires_at: Any) -> str:
        """Format time remaining until expiry.

        Args:
            expires_at: Expiry datetime.

        Returns:
            Formatted string like "in 2 hours".
        """
        from datetime import datetime

        now = datetime.now(UTC)
        remaining = (expires_at - now).total_seconds()

        if remaining < 3600:  # Less than 1 hour
            minutes = max(1, round(remaining / 60))
            return f"in {minutes} minute{'s' if minutes != 1 else ''}"
        hours = round(remaining / 3600)
        return f"in {hours} hour{'s' if hours != 1 else ''}"

    def _maybe_suggest_tutorial(self) -> None:
        """Show a tutorial suggestion toast on the user's first login."""
        if self._prefs_manager.get("tutorial_welcome_suggested", False):
            return

        self._prefs_manager.set("tutorial_welcome_suggested", True)

        from lightfall.ui.toast import ToastManager

        toast_manager = ToastManager.get_instance()
        toast_manager.info(
            "New to Lightfall?",
            "Take a quick tour of the interface via Help > Welcome Tutorial.",
            duration=60000,
        )

    @Slot(Theme)
    def _on_theme_changed(self, theme: Theme) -> None:
        """Handle theme change."""
        self._apply_theme()

    @Slot(object)
    def _on_pref_theme_changed(self, value: Any) -> None:
        """Handle theme preference changes."""
        # Use string-based API to support plugin themes
        self._theme_manager.set_theme_by_name(str(value))

    @Slot(str, object)
    def _on_panel_registered(self, panel_id: str, metadata: Any) -> None:
        """Handle panel registration from registry.

        Updates the View > Panels menu to include the new panel.

        Args:
            panel_id: The registered panel ID.
            metadata: Panel metadata.
        """
        self._update_panels_menu()

    @Slot(str)
    def _on_panel_unregistered(self, panel_id: str) -> None:
        """Handle panel unregistration from registry.

        Updates the View > Panels menu to remove the panel.

        Args:
            panel_id: The unregistered panel ID.
        """
        self._update_panels_menu()

    def _on_panel_focused(self, panel_id: str) -> None:
        """Handle panel focus change from docking manager."""
        self.panel_activated.emit(panel_id)

    # Action handlers

    def _on_preferences(self) -> None:
        """Open preferences dialog."""
        dialog = PreferencesDialog(self)
        dialog.exec()

    def _on_welcome_tutorial(self) -> None:
        """Start the welcome tutorial."""
        from lightfall.ui.tutorial import TutorialManager

        manager = TutorialManager.get_instance()
        manager.start("welcome", self)

    def _on_setup_wizard(self) -> None:
        """Open the setup wizard (Help → Setup wizard…)."""
        from lightfall.setup import wizard

        wizard.open_setup_wizard(self)

    def _on_about(self) -> None:
        """Show about dialog."""
        from lightfall.ui.dialogs import show_about_dialog

        show_about_dialog(self)

    def _on_report_bug(self) -> None:
        """Show bug report dialog."""
        from lightfall.ui.dialogs import report_bug

        report_bug(self)

    def _on_login(self) -> None:
        """Show login dialog."""
        from lightfall.ui.dialogs import LoginDialog

        dialog = LoginDialog(self)
        dialog.exec()

    def _on_request_unlock(self) -> None:
        """Show the Request Unlock dialog for a caproxy attested lease."""
        from lightfall.ui.dialogs import LeaseRequestDialog

        dialog = LeaseRequestDialog(self)
        dialog.exec()

    def _on_logout(self) -> None:
        """Logout current user. Confirm if the RunEngine is currently active."""
        if self._re_active_for_logout_gate():
            from PySide6.QtWidgets import QMessageBox

            reply = QMessageBox.question(
                self,
                "Confirm logout",
                "The RunEngine is currently active. Logging out will not stop "
                "it, but data writes may be rejected once your session ends. "
                "Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        import asyncio

        from lightfall.utils.threads import QThreadFuture

        def do_logout() -> None:
            asyncio.run(self._session_manager.logout())

        QThreadFuture(do_logout, name="logout").start()

    def _re_active_for_logout_gate(self) -> bool:
        """Return True if the RunEngine is RUNNING or PAUSED.

        Read errors (no engine, plugin not loaded, etc.) return False --
        logout proceeds. The gate is a UX safety net, not a correctness
        barrier.
        """
        try:
            from lightfall.acquire.engine import EngineState, get_engine
            engine = get_engine()
            return engine is not None and engine.state in (
                EngineState.RUNNING, EngineState.PAUSED,
            )
        except Exception:
            return False

    def _update_user_menu(self, user: Any) -> None:
        """Update user menu state based on current user.

        Args:
            user: The current User object.
        """
        from lightfall.auth.session import ANONYMOUS_USER

        is_authenticated = user.username != ANONYMOUS_USER.username
        expired = is_authenticated and self._session_manager.state == AuthState.EXPIRED

        # Login stays available while a session is live so it can be renewed early.
        self._login_action.setEnabled(True)
        self._logout_action.setEnabled(is_authenticated)

        if expired:
            self._user_info_action.setText(f"Session expired: {user.display_name}")
        elif is_authenticated:
            self._user_info_action.setText(f"Logged in as: {user.display_name}")
        else:
            self._user_info_action.setText("Guest")

    # Window state

    def _save_window_state(self) -> None:
        """Save window state to preferences."""
        from PySide6.QtCore import QSettings

        settings = QSettings("ALS", "NCS")
        settings.setValue("mainwindow/geometry", self.saveGeometry())

        # Save docking state
        if self._docking_manager:
            self._docking_manager.save_state(settings)

        self.statusBar().showMessage("Layout saved", 3000)

    def _restore_window_geometry(self) -> bool:
        """Restore saved window geometry (size/position/maximize).

        Geometry needs no panels, so it is restored up-front in showEvent — the
        window appears at its saved size immediately rather than at the default
        size until the post-login plugin wave finishes building the panel layout.

        Returns:
            True if a saved geometry was applied.
        """
        from PySide6.QtCore import QSettings

        settings = QSettings("ALS", "NCS")
        geometry = settings.value("mainwindow/geometry")
        if geometry:
            self.restoreGeometry(geometry)
            return True
        return False

    def _restore_dock_state(self) -> bool:
        """Restore saved dock-panel layout.

        Requires the deferred panels to be registered first
        (setup_default_layout), so this runs from _finalize_layout_if_ready
        after the post-login plugin wave — never before geometry restore.

        Returns:
            True if docking state was restored.
        """
        from PySide6.QtCore import QSettings

        settings = QSettings("ALS", "NCS")
        docking_restored = False
        if self._docking_manager:
            docking_restored = self._docking_manager.restore_state(settings)
        if docking_restored:
            self.statusBar().showMessage("Layout restored", 3000)
        return docking_restored

    # Lifecycle

    def showEvent(self, event) -> None:
        """Handle show event."""
        super().showEvent(event)

        # Only act on the first show - subsequent shows must not re-trigger
        # layout finalization / state restoration.
        if self._initial_show_done:
            return
        self._initial_show_done = True

        # The window shows after the modal login dialog, before the post-login
        # plugin wave has registered any panels. Restore the saved window
        # geometry up-front so the window appears at its saved size/position
        # immediately (no default-size -> saved-size jump). The panel/dock
        # layout is built and its docking state restored from the post-login
        # loading_complete path (_on_plugin_loading_complete ->
        # _finalize_layout_if_ready), gated on _window_shown; whichever of
        # (show, loading_complete) happens last triggers the finalize.
        self._window_shown = True
        if self._config_manager and self._config_manager.get(
            "ui.remember_geometry", True
        ):
            self._restore_window_geometry()
        self._finalize_layout_if_ready()

    def _on_plugin_loading_complete(self, successful: int, failed: int) -> None:
        """The post-login plugin wave finished.

        Panels register with PanelRegistry during the wave, so the default
        layout is built here (not pre-login). Restoration of any saved docking
        state and proactive panel init are deferred to _finalize_layout_if_ready
        so they run only once the window is shown too — preserving the invariant
        that panels are registered before the layout referencing them is applied.
        """
        self._plugins_loaded = True
        self._ensure_default_layout()
        self._finalize_layout_if_ready()

    def _ensure_default_layout(self) -> None:
        """Build the default panel layout exactly once (panels now registered)."""
        if self._default_layout_built:
            return
        self._default_layout_built = True
        self.setup_default_layout()

    def _finalize_layout_if_ready(self) -> None:
        """Restore saved dock state (if any) and start proactive init — once.

        Runs only after BOTH the window is shown AND the post-login plugin wave
        has completed (so panels are registered). Window geometry is already
        restored in showEvent; here we restore the dock-panel layout on top of
        the freshly-registered panels. setup_default_layout sets
        ``_default_layout_applied``: True on a first run (fresh default applied,
        nothing to restore) or False when a saved layout exists.
        """
        if not (self._window_shown and self._plugins_loaded):
            return
        if self._layout_finalized:
            return
        self._layout_finalized = True

        # Content clash warnings held since startup (login dialog, plugin wave) go
        # out now, as one batch over the shown window.
        self._clash_notifier.arm()

        if (
            not self._default_layout_applied
            and self._config_manager
            and self._config_manager.get("ui.remember_geometry", True)
        ):
            self._restore_dock_state()

        self._maybe_start_proactive_init()

    def _maybe_start_proactive_init(self) -> None:
        """Start proactive panel init once window shown + plugins loaded."""
        if self._window_shown and self._plugins_loaded and self._docking_manager:
            self._docking_manager.start_proactive_init()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Handle close event."""
        self.about_to_close.emit()

        # Save window state if preference set
        if self._config_manager and self._config_manager.get("ui.remember_geometry", True):
            self._save_window_state()

        # Check if any panel has unsaved work (force=True to ignore closable flag)
        for panel_id in self.list_open_panels():
            panel = self.get_panel(panel_id)
            if panel and not panel.can_close(force=True):
                # Panel has unsaved work or other reason to prevent shutdown
                from lightfall.utils.restart import cancel_restart

                cancel_restart()
                event.ignore()
                return

        self.close_confirmed.emit()

        # Cleanup status bar manager
        if self._statusbar_manager:
            self._statusbar_manager.cleanup()

        event.accept()
        logger.info("Main window closed")

    # Introspection for MCP tools

    def get_introspection_data(self) -> dict[str, Any]:
        """Get introspection data for Claude MCP tools.

        Returns:
            Dictionary with window state and panel information.
        """
        data = {
            "window_title": self.windowTitle(),
            "geometry": {
                "x": self.x(),
                "y": self.y(),
                "width": self.width(),
                "height": self.height(),
            },
            "is_visible": self.isVisible(),
            "is_maximized": self.isMaximized(),
            "is_fullscreen": self.isFullScreen(),
            "available_panels": [
                meta.id
                for meta in self._panel_registry.list_available(
                    self._session_manager.current_user
                )
            ],
            "theme": self._theme_manager.theme.value,
            "user": self._session_manager.current_user.username,
            "auth_state": self._session_manager.state.name,
        }

        # Add docking introspection
        if self._docking_manager:
            docking_data = self._docking_manager.get_introspection_data()
            data["open_panels"] = docking_data.get("panels", [])
            data["active_panel"] = docking_data.get("active_panel")
            data["sidebar_groups"] = docking_data.get("sidebar_groups", {})
        else:
            data["open_panels"] = []
            data["active_panel"] = None
            data["sidebar_groups"] = {}

        # Add status bar introspection
        if self._statusbar_manager:
            data["statusbar"] = self._statusbar_manager.get_introspection_data()

        return data


def _service_label(service: str) -> str:
    """Human name for a session-key service id ("csm:https://host" -> "CSM (host)")."""
    if service.startswith("csm:"):
        return f"CSM ({service.partition('://')[2] or service[4:]})"
    return {"tiled": "Tiled", "logbook": "Logbook"}.get(service, service)
