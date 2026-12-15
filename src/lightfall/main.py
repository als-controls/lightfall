"""Main entry point for the Lightfall application."""

from __future__ import annotations

import os
import sys

# Set Windows AppUserModelID BEFORE any Qt imports.
# This must happen before COM/Qt initialization for the taskbar icon to work.
# See: https://stackoverflow.com/a/1552105
if sys.platform == "win32":
    import ctypes
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("gov.lbl.als.lightfall")


def _ensure_std_streams() -> None:
    """Give the process real stdout/stderr when launched without a console.

    Under pythonw / the ``lightfall-gui`` gui-script, ``sys.stdout`` and
    ``sys.stderr`` are ``None``. Libraries that call ``sys.stdout.flush()``
    unguarded then raise — notably bluesky's ``RunEngine._run`` cleanup, which
    left the RunEngine stuck in "running" after every successful plan. Point
    missing streams (and their ``__stdout__``/``__stderr__`` originals) at
    ``os.devnull``. Must run before the RunEngine is created.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            stream = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
            setattr(sys, name, stream)
            if getattr(sys, f"__{name}__", None) is None:
                setattr(sys, f"__{name}__", stream)


_ensure_std_streams()

# Install crash diagnostics before QApplication is constructed so
# faulthandler is enabled and Qt environment knobs (QT_LOGGING_RULES) are
# in place when Qt's logging system is first read. PySide6 is transitively
# imported by lightfall.utils, but importing the package does not construct a
# QCoreApplication — env vars are still in time.
from lightfall.utils import crash_diagnostics, startup_timeline  # noqa: E402

_diag_dir = crash_diagnostics.install()

# PySide6 is loaded by now; stop shiboken re-reading every imported module's
# source (see lightfall.utils.qt_import_hook; ~1 s warm, ~25 s cold).
from lightfall.utils.qt_import_hook import skip_pyside_feature_scan  # noqa: E402

skip_pyside_feature_scan()

from typing import TYPE_CHECKING  # noqa: E402


def _configure_remote_display() -> None:
    """Configure environment for remote displays BEFORE Qt is imported.

    Detects VNC/remote X11 and sets environment variables for software rendering.
    Must run before any Qt imports.
    """
    # Check for VNC-specific environment variables
    if os.environ.get("VNCDESKTOP") or os.environ.get("VNC_SESSION"):
        is_remote = True
    else:
        # Check DISPLAY for remote X11 or high display numbers (VNC)
        display = os.environ.get("DISPLAY", "")
        is_remote = False
        if display:
            # Remote X11: hostname:0
            if ":" in display and not display.startswith(":"):
                is_remote = True
            else:
                # High display numbers often indicate VNC (:1, :2, etc.)
                try:
                    display_num = int(display.split(":")[1].split(".")[0])
                    if display_num > 0:
                        is_remote = True
                except (IndexError, ValueError):
                    pass

    if is_remote:
        # Disable Vulkan at the loader level
        os.environ.setdefault("VK_ICD_FILENAMES", "")
        os.environ.setdefault("VK_DRIVER_FILES", "")
        # Force software rendering for Mesa/OpenGL
        os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
        # Qt software rendering
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        os.environ.setdefault("QT_OPENGL", "software")
        os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
        # Chromium flags for WebEngine
        existing = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
        remote_flags = [
            "--disable-gpu",
            "--disable-gpu-compositing",
            "--disable-vulkan",
            "--disable-features=Vulkan,VulkanFromANGLE,UseSkiaRenderer",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
        for flag in remote_flags:
            if flag not in existing:
                existing = f"{existing} {flag}".strip()
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = existing


# Configure remote display BEFORE any Qt imports
_configure_remote_display()

from lightfall.acquire import get_engine  # noqa: E402
from lightfall.acquire.plans import get_registry as get_plan_registry  # noqa: E402
from lightfall.auth.session import AuthState, SessionManager  # noqa: E402
from lightfall.config import ConfigManager  # noqa: E402
from lightfall.core import LFApplication  # noqa: E402
from lightfall.devices import DeviceCatalog  # noqa: E402
from lightfall.devices.backend_types import BackendTypeRegistry  # noqa: E402
from lightfall.devices.backend_types.follow import follow_backend_rows  # noqa: E402
from lightfall.devices.backend_types.rows import (  # noqa: E402
    build_context,
    load_or_migrate,
)
from lightfall.devices.backend_types.rows import (  # noqa: E402
    resolve_enabled_backends as _resolve_enabled_backends,  # noqa: F401  (re-export for tests)
)
from lightfall.devices.backend_types.session import (  # noqa: E402
    current_session_mode,
    start_session_mode,
)
from lightfall.devices.backend_types.startup import install_backend_rows  # noqa: E402
from lightfall.ui import LFMainWindow  # noqa: E402
from lightfall.ui.panels.registry import PanelRegistry  # noqa: E402
from lightfall.ui.preferences import PreferencesManager  # noqa: E402
from lightfall.ui.theme import ThemeManager  # noqa: E402
from lightfall.ui.widgets.warning_banner import DismissableWarningBanner  # noqa: E402
from lightfall.utils.data_migration import migrate_legacy_data_dir  # noqa: E402
from lightfall.utils.editor_launcher import CodeEditor, is_editor_available  # noqa: E402
from lightfall.utils.logging import logger  # noqa: E402
from lightfall.utils.sentry import clear_user as sentry_clear_user  # noqa: E402
from lightfall.utils.sentry import init_sentry  # noqa: E402
from lightfall.utils.sentry import set_user as sentry_set_user  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable

    from lightfall.plugins import PluginLoader


def _setup_auth(config: ConfigManager) -> None:
    """Setup authentication provider based on configuration.

    Set environment variable NCS_AUTH=local to force local auth for development.
    The logic lives in lightfall.setup.services.configure_auth (the setup wizard re-runs it).
    """
    from lightfall.setup.services import configure_auth

    configure_auth(config)


def _setup_services(app: LFApplication, config: ConfigManager) -> None:
    """Setup application services."""
    # Facility bootstrap (setup wizard): layer bootstrap.yaml in before anything reads
    # config, in particular before _setup_auth.
    from lightfall.setup.bootstrap import load_bootstrap_layer

    load_bootstrap_layer(config)

    # Register additional services
    services = app.services

    # Theme manager
    services.register(ThemeManager, ThemeManager.get_instance)

    # Session manager
    services.register(SessionManager, SessionManager.get_instance)

    # Preferences manager
    prefs = PreferencesManager.get_instance()
    prefs.set_config_manager(config)
    services.register_instance(PreferencesManager, prefs)

    # Panel registry - panels are registered via plugin system (preload plugins)
    # External entry point panels can still use lightfall.panels entry points via discover_plugins()
    registry = PanelRegistry.get_instance()
    services.register_instance(PanelRegistry, registry)

    # Device catalog with mock backend
    device_catalog = DeviceCatalog.get_instance()
    services.register_instance(DeviceCatalog, device_catalog)

    # Initialize connection manager with settings
    from lightfall.devices.connection_manager import DeviceConnectionManager

    connection_manager = DeviceConnectionManager.get_instance()
    connection_manager.load_settings()
    services.register_instance(DeviceConnectionManager, connection_manager)

    # Pipeline client - lazy singleton so IPCService and Tiled URL settings
    # are read at first request, not at startup.
    from lightfall.acquire.triggers.manager import TriggerManager
    from lightfall.pipelines import PipelineClient

    def _build_pipeline_client() -> PipelineClient:
        import socket

        from lightfall.core.services import ServiceRegistry
        from lightfall.ipc.service import IPCService
        from lightfall.services.tiled_service import get_tiled_base_url

        ipc = ServiceRegistry.get_instance().get(IPCService)
        session_manager = SessionManager.get_instance()
        return PipelineClient(
            ipc=ipc,
            host=socket.gethostname(),
            tiled_url=get_tiled_base_url().rstrip("/") + "/api/v1",
            key_provider=session_manager.get_minted_key,
        )

    services.register(PipelineClient, _build_pipeline_client)

    def _build_trigger_manager() -> TriggerManager:
        from lightfall.core.services import ServiceRegistry

        def _submit_via_pipeline_client(
            *,
            pipeline: str,
            run_uid: str,
            parameters: dict,
            input_access_blob: dict,
        ) -> None:
            client = ServiceRegistry.get_instance().get(PipelineClient, None)
            if client is None:
                logger.warning(
                    "TriggerManager: no PipelineClient registered; "
                    "dropping fire for pipeline={} run_uid={}",
                    pipeline, run_uid,
                )
                return
            session = SessionManager.get_instance()
            user_id = session.current_user.attributes.get(
                "preferred_username", ""
            )
            try:
                client.submit(
                    pipeline=pipeline,
                    input_run_uid=run_uid,
                    parameters=parameters,
                    input_access_blob=input_access_blob,
                    user_id=user_id,
                )
            except Exception as exc:
                logger.error(
                    "TriggerManager: submit failed for pipeline={} run_uid={}: {}",
                    pipeline, run_uid, exc,
                )

        return TriggerManager(
            engine=get_engine(),
            submit_callable=_submit_via_pipeline_client,
        )

    services.register(TriggerManager, _build_trigger_manager)

    logger.debug("Application services registered")


def _setup_ca_tunnel() -> None:
    """Start the CA UDP-to-TCP tunnel if configured.

    When connecting to a remote CA Gateway through an SSH tunnel,
    CA clients need UDP for PV search but SSH only forwards TCP.
    This service bridges the gap by forwarding local UDP packets
    through the TCP tunnel.

    Must run BEFORE any EPICS/ophyd initialization.
    """
    prefs = PreferencesManager.get_instance()

    enabled = prefs.get("ca_tunnel_enabled", False)
    if not enabled:
        return
    mode = current_session_mode()
    if mode is not None:
        logger.info("CA tunnel not started: {} sets the EPICS addresses", mode.label)
        return

    gateway = prefs.get("ca_tunnel_gateway", "localhost:5099")

    from lightfall.services.ca_tunnel import CATunnelService

    service = CATunnelService.get_instance()
    if service.start(gateway=gateway):
        logger.info("CA tunnel active: gateway={}", gateway)

        # Increase connection timeout for tunneled connections.
        # ophyd passes timeout=1.0 to caproto's PV.wait_for_connection,
        # which is too tight for initial SSH-tunneled connections.
        # Use 3s minimum — enough for the tunnel round-trip without
        # making the UI sluggish for unconnected PVs.
        _tunnel_min_timeout = 3.0
        try:
            from caproto.threading.pyepics_compat import PV as _CaprotoPV

            _orig_wait = _CaprotoPV.wait_for_connection
            _CaprotoPV._orig_wait_for_connection = _orig_wait

            def _patched_wait(self, timeout=None):
                if timeout is None or timeout < _tunnel_min_timeout:
                    timeout = _tunnel_min_timeout
                return _orig_wait(self, timeout=timeout)

            _CaprotoPV.wait_for_connection = _patched_wait
            logger.info(
                "Patched caproto PV.wait_for_connection minimum timeout to {}s",
                _tunnel_min_timeout,
            )
        except Exception as e:
            logger.debug("Could not patch caproto timeout: {}", e)
        # Schedule exponential backoff retries for failed device connections.
        # The tunnel may not be fully working when devices first try to connect.
        # Retry at 2s, 4s, 8s, 16s, 32s, 64s after device setup completes.
        def _schedule_retries():
            from PySide6.QtCore import QTimer

            from lightfall.utils.threads import QThreadFuture

            delays = [2000, 4000, 8000, 16000, 32000, 64000]  # ms

            def _do_reconnect():
                from lightfall.devices import DeviceCatalog

                catalog = DeviceCatalog.get_instance()
                return catalog.reconnect_failed_devices(timeout=5.0)

            def _on_done(result):
                connected, failed = result
                if connected > 0:
                    logger.info(
                        "CA tunnel retry: {} devices reconnected, {} still failed",
                        connected,
                        failed,
                    )
                if failed == 0 or not delays:
                    logger.info("CA tunnel retry: all reachable devices connected")
                    return
                # Schedule next retry
                if delays:
                    next_delay = delays.pop(0)
                    QTimer.singleShot(next_delay, _start_retry)

            def _start_retry():
                thread = QThreadFuture(
                    _do_reconnect,
                    callback_slot=_on_done,
                    name="ca-tunnel-retry",
                )
                thread.start()

            if delays:
                first_delay = delays.pop(0)
                QTimer.singleShot(first_delay, _start_retry)

        # Store for later — will be called after _setup_devices()
        app_module = __import__(__name__)
        app_module._ca_tunnel_schedule_retries = _schedule_retries
    else:
        logger.error("Failed to start CA tunnel for gateway={}", gateway)


def _setup_devices() -> None:
    """Setup the device catalog based on user preferences.

    Builds the DeviceCatalog from the ``device_backends`` rows
    (Settings -> Devices). Multiple backends, including several of one
    type, are merged into a single unified catalog; rows that need a login
    (CSM) load once the user is authenticated.
    """
    with startup_timeline.phase("setup_devices"):
        catalog = DeviceCatalog.get_instance()
        prefs = PreferencesManager.get_instance()

        rows = load_or_migrate(prefs)
        deferred = install_backend_rows(
            rows,
            registry=BackendTypeRegistry.get_instance(),
            catalog=catalog,
            ctx=build_context(prefs.get),
            session=SessionManager.get_instance(),
        )

        if catalog.backends:
            if catalog.connect_backends():
                backends_str = ", ".join(catalog.backends.keys())
                logger.info(
                    "Device catalog loading from [{}] (devices connect in the background)",
                    backends_str,
                )
            else:
                logger.error("Failed to connect device catalog")
        elif not deferred:
            if prefs.scopes_loading:
                logger.info("No device backends yet; waiting for scoped preferences to load")
            else:
                logger.warning("No device backends enabled (Settings -> Devices)")

        # Rows can still change: scoped prefs finish loading, the scope chain
        # switches, or a server-side edit arrives. Keep the catalog in step.
        follow_backend_rows(prefs, catalog=catalog, initial_rows=rows)


def _start_devices() -> None:
    """Build and connect the device catalog, then start any CA tunnel retries."""
    with startup_timeline.phase("start_devices"):
        _setup_devices()

        app_module = __import__(__name__)
        retry_fn = getattr(app_module, "_ca_tunnel_schedule_retries", None)
        if retry_fn:
            retry_fn()
            del app_module._ca_tunnel_schedule_retries


def _make_device_starter() -> Callable[[], None]:
    """One-shot that starts the device catalog on the next event-loop turn.

    Called when the startup login screen (or first-run wizard) is dismissed.
    Deferring one turn lets ``app.run()`` show the main window first. Devices
    used to load before login: backend workers were queued pre-login and
    their results registered inside the login dialog's event loop. Rows that
    need a login (CSM) still wait for AUTHENTICATED if the user chose guest.
    """
    from PySide6.QtCore import QTimer

    started = False

    def start() -> None:
        nonlocal started
        if started:
            return
        started = True
        QTimer.singleShot(0, _start_devices)

    return start


def _setup_bluesky(app: LFApplication) -> None:
    """Setup Bluesky engine and plan registry.

    Initializes the BlueskyEngine singleton and plan registry
    for use by the BlueskyPanel.
    """
    services = app.services

    # Get/create engine singleton
    engine = get_engine()
    services.register_instance(type(engine), engine)

    # SCAN_RUN check + submitted_by stamp on every queued plan (warn-only
    # unless the engine_permission_mode preference says "enforce").
    from lightfall.auth import engine_guard

    engine_guard.install(engine)

    # Get/create plan registry with standard bluesky plans
    plan_registry = get_plan_registry()
    services.register_instance(type(plan_registry), plan_registry)

    # Load user-defined plans from ~/lightfall/plans/
    from lightfall.acquire.plans import UserPlanService

    user_plan_service = UserPlanService.get_instance()
    results = user_plan_service.load_all_plans()
    user_plan_count = sum(1 for _, r in results if not isinstance(r, Exception))
    services.register_instance(UserPlanService, user_plan_service)

    logger.info(
        "Bluesky initialized: engine state={}, {} plans available ({} user plans)",
        engine.state_name,
        len(plan_registry),
        user_plan_count,
    )


def _setup_tiled(app: LFApplication, config: ConfigManager) -> None:
    """Setup Tiled service if configured.

    Initializes the TiledService singleton and connects to the
    Tiled server if enabled in preferences.

    Args:
        app: The NCS application instance.
        config: The configuration manager.
    """
    from lightfall.services.tiled_service import TiledService
    from lightfall.setup.services import configure_tiled, watch_tiled_preferences

    configure_tiled(config)
    # Scoped values (beamline/branch/user) only resolve after login; re-apply then.
    watch_tiled_preferences(config)
    app.services.register(TiledService, TiledService.get_instance)


def _setup_monitor(app, window) -> None:
    """Start the proactive monitor service (subscribes to the engine, surfaces
    observations to toasts + the Monitor panel + the Claude hand-off)."""
    from lightfall.monitor.service import MonitorService
    svc = MonitorService.get_instance()
    svc.set_window(window)
    svc.start()
    try:
        app.services.register(MonitorService, MonitorService.get_instance)
    except Exception:  # noqa: BLE001 — service registry is best-effort
        logger.debug("could not register MonitorService with app.services")


def _setup_agent_specs() -> None:
    """Bootstrap the AgentSpecRegistry with the core and user agent-file scopes.

    Registers the built-in shipped agent definitions ("core" scope) and the
    user's ``~/lightfall/agents`` directory ("user" scope) and the synced
    facility/beamline/branch agents, then starts
    watching the user directory for live edits. Must run before any
    ``QtClaudeAgent`` (or ``MonitorAdvisor``) is constructed, since those
    consult the registry for their system prompts.

    Beamline packages contribute their own agent definitions via the public
    ``AgentSpecRegistry.get_instance().register_scope_dir("beamline", path)``
    API (the "package" slot; "beamline" is kept as an alias), called from
    their own plugin init code (e.g. an ``EnginePlugin`` or
    ``ToolPlugin`` subclass's ``setup()``). No loader-level hook is required.
    """
    from lightfall.agents import builtin_agents_dir, user_agents_dir
    from lightfall.agents.registry import AgentSpecRegistry
    from lightfall.content.sources import default_synced_items

    reg = AgentSpecRegistry.get_instance()
    reg.register_scope_dir("core", builtin_agents_dir())
    reg.register_scope_dir("user", user_agents_dir())
    reg.set_synced(default_synced_items("agent"))
    reg.watch_user_dir()


def _register_builtin_plugin_types(loader: PluginLoader) -> None:
    """Register every built-in plugin type with the loader.

    Manifest entries whose ``type_name`` is not registered here are silently
    skipped by ``PluginLoader._process_manifest``, so this list is the single
    source of truth for which plugin types Lightfall understands. Theme must be
    registered first so it can load before appearance settings.

    Args:
        loader: The plugin loader to configure.
    """
    from lightfall.monitor.monitor_plugin import MonitorPlugin
    from lightfall.plugins.auth_provider_plugin import AuthProviderPlugin
    from lightfall.plugins.controller_plugin import ControllerPlugin
    from lightfall.plugins.device_backend_plugin import DeviceBackendPlugin
    from lightfall.plugins.engine_plugin import EnginePlugin
    from lightfall.plugins.panel_plugin import PanelPlugin
    from lightfall.plugins.plan_plugin import PlanPlugin
    from lightfall.plugins.service_plugin import ServicePlugin
    from lightfall.plugins.settings_plugin import SettingsPlugin
    from lightfall.plugins.statusbar_plugin import StatusBarPlugin
    from lightfall.plugins.theme_plugin import ThemePlugin
    from lightfall.plugins.tool_plugin import ToolPlugin
    from lightfall.plugins.visualization_plugin import VisualizationPlugin

    loader.register_plugin_type("theme", ThemePlugin)
    loader.register_plugin_type("settings", SettingsPlugin)
    loader.register_plugin_type("engine", EnginePlugin)
    loader.register_plugin_type("tool", ToolPlugin)
    loader.register_plugin_type("monitor", MonitorPlugin)
    loader.register_plugin_type("statusbar", StatusBarPlugin)
    loader.register_plugin_type("controller", ControllerPlugin)
    loader.register_plugin_type("panel", PanelPlugin)
    loader.register_plugin_type("device_backend", DeviceBackendPlugin)
    loader.register_plugin_type("plan", PlanPlugin)
    loader.register_plugin_type("visualization", VisualizationPlugin)
    loader.register_plugin_type("auth_provider", AuthProviderPlugin)
    loader.register_plugin_type("service", ServicePlugin)


def _setup_plugins(app: LFApplication) -> None:
    """Setup the plugin system and load preload plugins.

    This must be called BEFORE creating the main window to ensure
    preload plugins (like appearance/theme) can apply settings before
    any UI is shown.

    Args:
        app: The Lightfall application instance.
    """
    from lightfall.plugins import PluginLoader, PluginRegistry
    from lightfall.plugins.builtin_manifest import builtin_manifest

    services = app.services

    # Create registry and loader
    registry = PluginRegistry()
    loader = PluginLoader(registry)

    # Register plugin types (theme must be first to load before appearance settings)
    _register_builtin_plugin_types(loader)

    # Load built-in manifest first
    loader.load_manifest(builtin_manifest)

    # Discover external manifests from entry points
    loader.discover_manifests()

    # Load preload plugins synchronously BEFORE creating main window
    # This ensures theme is applied before any UI appears
    preload_ok, preload_failed = loader.load_preload_plugins()
    if preload_ok > 0 or preload_failed > 0:
        logger.info(
            "Preload plugins: {} successful, {} failed",
            preload_ok,
            preload_failed,
        )

    # Register services
    services.register_instance(PluginRegistry, registry)
    services.register_instance(PluginLoader, loader)

    # Initialize the main-thread invoker now, at startup. It used to be set up
    # as a side effect of loader.start_loading() running here; deferring the
    # wave to post-login (below) moved that init too late, so anything using
    # invoke_in_main_thread() before/during login (e.g. an auth provider
    # marshaling work to the GUI thread) silently dropped its callback. Set it
    # up explicitly so cross-thread marshaling works from startup onward.
    from lightfall.utils.threads import initialize_main_thread_invoker

    initialize_main_thread_invoker()

    # NOTE: the background plugin wave (loader.start_loading) is intentionally
    # NOT started here. Only login-window plugins (auth providers, theme) load
    # before login via load_preload_plugins() above; everything else loads after
    # authentication. main() arms the wave via _arm_post_login_plugin_load().
    # See docs/superpowers/specs/2026-06-20-post-login-plugin-loading-design.md.

    logger.debug("Plugin system initialized")


def _arm_post_login_plugin_load(
    loader: PluginLoader, session_manager: SessionManager
) -> Callable[[], None]:
    """Arm a one-shot that starts the background plugin wave after login.

    ``loader.start_loading`` is deferred from startup to the first
    ``AUTHENTICATED`` transition, so non-login plugins (and any I/O they do on
    load/first render) never run while the modal login screen is up.

    Returns a ``fire()`` callable for the caller to invoke once the startup
    login dialog has closed: guest / cancelled outcomes never reach
    ``AUTHENTICATED`` but the app still runs (anonymously), so it must still
    load the post-login wave. ``fire()`` is idempotent — whichever of (the
    ``AUTHENTICATED`` transition, the already-authenticated guard, the caller's
    ``fire()``) happens first starts the wave; the rest are no-ops.

    See docs/superpowers/specs/2026-06-20-post-login-plugin-loading-design.md.
    """
    state = {"fired": False}

    def fire() -> None:
        if state["fired"]:
            return
        state["fired"] = True
        with startup_timeline.phase("post_login_plugin_wave"):
            logger.info("Starting post-login plugin wave")
            loader.start_loading()

    def _on_state_changed(new_state: AuthState, _old_state: AuthState) -> None:
        if new_state == AuthState.AUTHENTICATED:
            fire()

    session_manager.state_changed.connect(_on_state_changed)

    # Defensive: a cached token / auto-login / NCS_AUTH dev override may already
    # be authenticated before we arm — fire now so we don't wait for a
    # transition that won't come.
    if session_manager.is_authenticated:
        fire()

    return fire


def _setup_user_plugins(app: LFApplication) -> None:
    """Load user-defined plugins from ~/lightfall/plugins/.

    User plugins are Python files in ~/lightfall/plugins/. Plugin classes
    auto-register via PluginType.__init_subclass__ when defined, so user
    files do not need explicit Registry.register() calls.

    Args:
        app: The Lightfall application instance.
    """
    from lightfall.plugins.user_plugins import UserPluginService

    services = app.services

    # Create and initialize the service
    service = UserPluginService.get_instance()

    # Load user plugins: synced scopes (this machine's content store) plus
    # ~/lightfall/plugins/, the most specific copy of each name winning
    results = service.load_all_plugins()
    user_plugin_count = sum(1 for _, err in results if err is None)

    # Enable hot-reload by default
    service.enable_hot_reload(True)

    # Register service
    services.register_instance(UserPluginService, service)

    if user_plugin_count > 0:
        logger.info("Loaded {} user plugin(s)", user_plugin_count)
    else:
        logger.debug("No user plugins loaded")


def _show_startup_login(window: LFMainWindow) -> None:
    """Show login dialog on application startup.

    Creates an independent dialog (parent=None) so it gets its own
    taskbar entry on Windows, rather than being owned by the hidden
    main window.

    Args:
        window: The main window instance (unused, kept for API compatibility).
    """
    with startup_timeline.phase("show_startup_login"):
        from lightfall.resources import get_app_icon
        from lightfall.ui.dialogs import LoginDialog
        from lightfall.ui.dialogs.login_dialog import LoginResult

        # Create dialog without parent - gets its own taskbar entry
        dialog = LoginDialog(
            parent=None,
            title="Welcome to Lightfall",
            allow_guest=True,
            show_on_expiry=False,
        )

        # Explicitly set icon for taskbar (required when parent=None)
        app_icon = get_app_icon()
        if not app_icon.isNull():
            dialog.setWindowIcon(app_icon)
            sizes = app_icon.availableSizes()
            logger.info("Login dialog icon set ({} sizes: {})", len(sizes), sizes)
        else:
            logger.warning("App icon is null for login dialog")

        # Verify icon was set on dialog
        dialog_icon = dialog.windowIcon()
        logger.info("Dialog windowIcon isNull: {}", dialog_icon.isNull())

        dialog.exec()
        login_result = dialog.login_result

        if login_result == LoginResult.AUTHENTICATED:
            logger.info("User authenticated at startup")
        elif login_result == LoginResult.GUEST:
            logger.info("User chose guest mode at startup")
        else:
            logger.info("User cancelled login dialog")


def _startup_login(
    window: LFMainWindow, config: ConfigManager, fire_plugin_wave: Callable[[], None]
) -> None:
    """Startup sign-in. First run (``setup.completed`` unset): skip the login dialog and
    open the setup wizard over the shown window; its Sign-in step logs in. Later runs:
    the usual login dialog."""
    with startup_timeline.phase("startup_login"):
        from lightfall.setup.progress import is_setup_completed

        if is_setup_completed(config):
            _show_startup_login(window)
            # Guest / cancelled login never reaches AUTHENTICATED, but the app still runs
            # anonymously: start the wave now that the login screen is dismissed (no-op if
            # the AUTHENTICATED transition already started it).
            fire_plugin_wave()
            return

        from lightfall.setup import wizard

        # app.run() shows the window; the wizard opens on the first event-loop turn. The
        # wave starts on AUTHENTICATED (Sign-in step) or when the wizard closes.
        wizard.schedule_first_run_wizard(window, on_closed=fire_plugin_wave)


def _setup_session_expiry_handler(window: LFMainWindow) -> None:
    """Setup handler to show login dialog when session expires.

    Args:
        window: The main window instance.
    """
    from lightfall.ui.dialogs import LoginDialog

    session_manager = SessionManager.get_instance()

    showing = {"dialog": False}

    def on_session_expired(message: str | None = None) -> None:
        """Show login dialog when session expires."""
        if showing["dialog"]:
            return
        showing["dialog"] = True
        try:
            dialog = LoginDialog(
                parent=window,
                title="Session Expired",
                message=message,
                allow_guest=True,
                show_on_expiry=True,
            )
            dialog.exec()
        finally:
            showing["dialog"] = False

    # Connect to state changed to detect session expiry and update Sentry context
    def on_state_changed(new_state, old_state) -> None:
        from lightfall.auth.session import AuthState

        if new_state == AuthState.AUTHENTICATED:
            # User logged in - set Sentry user context
            user = session_manager.current_user
            if user:
                sentry_set_user(
                    user_id=user.username,
                    username=user.username,
                    roles=user.roles,
                )
        elif new_state == AuthState.EXPIRED:
            # Not a logout: the user and everything they started stay as they are.
            name = session_manager.current_user.display_name
            logger.info("Session expired, showing login dialog")
            on_session_expired(
                f"The session for {name} has expired. Log in again to continue.\n"
                "Anything already running keeps running."
            )
        elif old_state == AuthState.AUTHENTICATED and new_state == AuthState.UNAUTHENTICATED:
            # Session expired or was invalidated - clear Sentry user context
            sentry_clear_user()
            if session_manager.replacing_session or session_manager.session is not None:
                return  # another user is logging in over the old session
            logger.info("Session ended, showing login dialog")
            on_session_expired()

    session_manager.state_changed.connect(on_state_changed)


def _check_editor_protocol(main_window: LFMainWindow) -> None:
    """Check if the configured editor's protocol handler is available.

    Shows a warning banner if PyCharm is selected but JetBrains Toolbox
    is not installed (jetbrains:// protocol not registered).

    Args:
        main_window: The main window to show the banner in.
    """
    prefs = PreferencesManager.get_instance()

    # Only check for PyCharm
    editor = prefs.get("code_editor", CodeEditor.VSCODE.value)
    if editor != CodeEditor.PYCHARM.value:
        return

    # Check if user has suppressed the warning
    if prefs.get("suppress_pycharm_warning", False):
        return

    # Check if jetbrains:// protocol is registered
    if is_editor_available(CodeEditor.PYCHARM):
        return

    # Show warning banner
    logger.warning("JetBrains Toolbox not detected, PyCharm code links may not work")

    from PySide6.QtCore import QTimer

    def show_banner() -> None:
        banner = DismissableWarningBanner(
            warning_id="jetbrains_toolbox",
            title="JetBrains Toolbox Required",
            message=(
                "Install JetBrains Toolbox for PyCharm code links to work. "
                "Toolbox registers the jetbrains:// protocol handler."
            ),
            parent=main_window.centralWidget(),
        )
        banner.permanently_dismissed.connect(
            lambda wid: prefs.set("suppress_pycharm_warning", True)
        )

        # Position at top of central widget
        banner.setFixedWidth(main_window.centralWidget().width() - 20)
        banner.move(10, 10)
        banner.show()
        banner.raise_()

    # Delay slightly to ensure window is fully shown
    QTimer.singleShot(500, show_banner)


def main() -> int:
    """Run the Lightfall application.

    Returns:
        Exit code (0 for success, non-zero for errors).
    """
    startup_timeline.mark_origin()

    # Before anything rewrites EPICS variables: a restart relaunches with these.
    from lightfall.utils.restart import remember_launch_env

    remember_launch_env()

    # One-time rebrand migration of the user data directory.
    migrate_legacy_data_dir()

    # Get/create the application singleton
    app = LFApplication.get_instance()

    # Initialize with default settings
    app.initialize(log_level="DEBUG")

    # Bridge Qt's internal warnings (thread-affinity violations, queued
    # connection failures, paint-event errors) into loguru. Must run after
    # PySide6.QtCore is importable, which app.initialize() guarantees.
    crash_diagnostics.install_qt_bridge()

    # Collect cyclic garbage only on the GUI thread, so worker threads never run Qt
    # destructors (pyqtgraph's GarbageCollector; LIGHTFALL_AUTO_GC=1 opts out).
    crash_diagnostics.install_gui_thread_gc()

    # Get config manager
    config: ConfigManager = app.services.get(ConfigManager)

    # Setup services (must be before Sentry so PreferencesManager has ConfigManager)
    with startup_timeline.phase("setup_services"):
        _setup_services(app, config)

    # Initialize Sentry error reporting (opt-in: requires SENTRY_DSN env var
    # or 'telemetry_dsn' preference; after services so proxy/preference
    # settings are available). init_sentry() logs why when inactive.
    if init_sentry():
        logger.info("Sentry error reporting initialized")

    # Install error collector to capture recent errors for bug reporting
    from lightfall.utils.error_collector import ErrorCollector

    ErrorCollector.get_instance().install()

    # Install full-tail log buffer so the embedded agent can look back
    # at recent activity when something unexpected happens.
    from lightfall.utils.log_buffer import LogBuffer

    LogBuffer.get_instance().install()

    # Setup authentication
    with startup_timeline.phase("setup_auth"):
        _setup_auth(config)

    # An exclusive device backend (e.g. a simulated beamline) sets the
    # session's EPICS environment before any EPICS client exists.
    start_session_mode(PreferencesManager.get_instance().get, BackendTypeRegistry.get_instance())

    # Start CA tunnel if configured (must be before device setup)
    with startup_timeline.phase("setup_ca_tunnel"):
        _setup_ca_tunnel()

    # The device catalog is NOT built here: it starts once the login screen is
    # dismissed and the main window shows (see _make_device_starter), so no
    # backend loads, and CSM's Instantiables are not fetched, before login.

    # Setup Bluesky RunEngine and plans
    with startup_timeline.phase("setup_bluesky"):
        _setup_bluesky(app)

    # Setup Tiled data catalog service
    with startup_timeline.phase("setup_tiled"):
        _setup_tiled(app, config)

    # Bootstrap the agent-spec registry (core + user scopes) before any
    # QtClaudeAgent/MonitorAdvisor can be constructed.
    with startup_timeline.phase("setup_agent_specs"):
        _setup_agent_specs()

    # Setup plugin system and load preload plugins (before main window)
    with startup_timeline.phase("setup_plugins"):
        _setup_plugins(app)

    # Load user plugins from ~/lightfall/plugins/
    with startup_timeline.phase("setup_user_plugins"):
        _setup_user_plugins(app)

    # Create and set main window (after preload plugins applied theme)
    with startup_timeline.phase("main_window_init"):
        window = LFMainWindow()
        window.set_config_manager(config)
        app.set_main_window(window)

    # Time window.show(), which app.run() calls just before the event loop.
    # Only when profiling: a normal session keeps the real bound method.
    if startup_timeline.enabled():
        _orig_window_show = window.show

        def _profiled_window_show(*args, **kwargs):
            with startup_timeline.phase("window.show"):
                return _orig_window_show(*args, **kwargs)

        window.show = _profiled_window_show  # type: ignore[method-assign]

    # Connect engine to menubar control
    engine = get_engine()
    window.set_engine(engine)

    # Start the proactive monitor service (subscribes to engine, surfaces observations)
    with startup_timeline.phase("setup_monitor"):
        _setup_monitor(app, window)

    # NOTE: the default panel layout is built from the PanelRegistry, which is
    # populated by the post-login plugin wave. It is therefore driven from the
    # main window's loading_complete handler (see _on_plugin_loading_complete),
    # not here pre-login.

    # Register built-in tutorials
    from lightfall.ui.tutorial import register_builtin_tutorials
    register_builtin_tutorials()

    # Check editor protocol handler (shows warning if PyCharm selected but Toolbox missing)
    _check_editor_protocol(window)

    # Setup session expiry handler
    with startup_timeline.phase("setup_session_expiry_handler"):
        _setup_session_expiry_handler(window)
        from lightfall.auth.activity import ActivityWatcher

        ActivityWatcher.install()

    # Wire the post-login plugin wave. start_loading() is deferred (see
    # _setup_plugins) so only login-window plugins load before login. The main
    # window builds its default layout and restores saved state off
    # loading_complete; connect that BEFORE arming so an already-authenticated
    # fast start can't emit loading_complete before the slot is connected.
    from lightfall.plugins import PluginLoader

    session_manager = SessionManager.get_instance()
    loader = app.services.get(PluginLoader, None)
    if loader is not None:
        def _on_wave_done(successful: int, failed: int) -> None:
            with startup_timeline.phase("build_layout_after_plugin_wave"):
                window._on_plugin_loading_complete(successful, failed)

        loader.loading_complete.connect(_on_wave_done)
        fire_plugin_wave = _arm_post_login_plugin_load(loader, session_manager)
    else:
        logger.warning(
            "PluginLoader service missing; post-login plugin wave not armed"
        )

        # No loader means no wave and no loading_complete to drive the layout.
        # Build the (empty) default layout directly so the window is still
        # usable rather than blank. Mirrors the pre-change unconditional
        # setup_default_layout()/proactive-init path.
        window._on_plugin_loading_complete(0, 0)

        def fire_plugin_wave() -> None:
            return None

    # Startup sign-in: the login dialog, or on first run the setup wizard. Both the
    # plugin wave and the device catalog start once that screen is dismissed.
    start_devices = _make_device_starter()

    def _on_login_screen_done() -> None:
        fire_plugin_wave()
        start_devices()

    # Warm heavy imports on a background thread while the login dialog is up:
    # the proactive panels' warmup_import modules (Assistant, IPython, ...)
    # and the Tiled writer patch. That time is otherwise paid on the GUI thread
    # after login, when the user is waiting on a frozen window.
    if window._docking_manager is not None:
        window._docking_manager.prewarm_imports(
            extra=("lightfall.services.tiled_writer_patch",)
        )

    _startup_login(window, config, _on_login_screen_done)

    # Register cleanup on exit — order matters:
    # 1. Stop CA tunnel (kills relay sockets, stops new data arriving)
    # 2. Disconnect devices (cancels ophyd connections)
    # 3. Disconnect caproto Context (tears down circuits + threads)
    # The watchdog ensures we exit within 5s even if caproto blocks.
    import threading as _threading

    from PySide6.QtCore import QCoreApplication

    def _cleanup_on_exit():
        # Schedule a hard exit as a safety net. If cleanup takes more
        # than 5 seconds (e.g. caproto ThreadPoolExecutor.shutdown()
        # blocks waiting for callbacks), force-terminate the process.
        import logging as _logging
        import os
        import time as _time

        # Mute caproto loggers during shutdown — stale commands arriving
        # on closed channels/circuits are expected and harmless.
        for _name in ("caproto", "caproto.ch", "caproto.circ", "caproto.ctx", "caproto.bcast"):
            _logging.getLogger(_name).setLevel(_logging.CRITICAL)

        def _log_active_threads(label: str = ""):
            threads = _threading.enumerate()
            non_daemon = [t for t in threads if not t.daemon and t.is_alive()]
            daemon = [t for t in threads if t.daemon and t.is_alive()]
            logger.info(
                "Active threads ({}): {} total, {} non-daemon, {} daemon",
                label, len(threads), len(non_daemon), len(daemon),
            )
            for t in non_daemon:
                logger.info(
                    "  [non-daemon] {!r} (ident={}, native_id={})",
                    t.name, t.ident, getattr(t, 'native_id', '?'),
                )
            for t in daemon:
                logger.debug(
                    "  [daemon]     {!r} (ident={}, native_id={})",
                    t.name, t.ident, getattr(t, 'native_id', '?'),
                )

        def _force_exit():
            _time.sleep(5)
            _log_active_threads("watchdog-5s")
            logger.warning("Shutdown taking too long, forcing exit")
            try:
                from lightfall.utils.restart import relaunch_if_requested

                relaunch_if_requested()
            except Exception as exc:
                logger.error("Restart during forced exit failed: {}", exc)
            sys.stderr.flush()
            sys.stdout.flush()
            os._exit(0)

        _threading.Thread(
            target=_force_exit, daemon=True, name="shutdown-watchdog"
        ).start()
        _cleanup_started = _time.monotonic()

        # 0a. Signal every Claude agent to stop (no join yet). Each worker
        #     disconnects its SDK client on its own thread while the steps
        #     below run; without this the SDK's atexit hook kills the
        #     still-connected CLIs and each reader logs "Fatal error in
        #     message reader" (GlitchTip LIGHTFALL-5).
        #     Looked up, not imported: no agent exists unless it was loaded.
        _claude_agent_mod = sys.modules.get("lightfall.claude.agent")
        _claude_workers = []
        if _claude_agent_mod is not None:
            try:
                _claude_workers = _claude_agent_mod.stop_all_agents()
            except Exception:
                pass

        # 0. Revoke this session's unleased service keys while the network
        #    stack is still fully alive. Keys embedded in dispatched pipeline
        #    jobs are exempt — detached executors may still be using them.
        try:
            from lightfall.auth.session import SessionManager

            SessionManager.get_instance().revoke_unleased_service_keys()
        except Exception:
            pass

        # 1. Halt any running Bluesky plan immediately so it doesn't
        #    try to read PVs while we're tearing down connections.
        try:
            import lightfall.acquire.engine as _eng_mod

            engine = _eng_mod._engine
            if engine is not None and hasattr(engine, '_RE') and engine._RE is not None:
                if engine._RE.state in ("running", "paused"):
                    logger.info("Halting Bluesky plan for shutdown")
                    engine._RE.halt()
        except Exception:
            pass

        # 2. Stop CA tunnel — kill the relay sockets so no more
        #    data arrives on caproto circuits. This prevents the
        #    "cannot schedule new futures after shutdown" errors that
        #    happen when data arrives after executor.shutdown().
        try:
            from lightfall.services.ca_tunnel import CATunnelService

            tunnel = CATunnelService.get_instance()
            if tunnel.is_running:
                tunnel.stop()
                logger.debug("CA tunnel stopped during shutdown")
        except Exception:
            pass

        # 3. Disconnect device catalog (ophyd devices, connection manager)
        try:
            catalog = DeviceCatalog.get_instance()
            catalog.disconnect_backends()
            logger.debug("Device catalog disconnected during shutdown")
        except Exception:
            pass

        # 4. Shut down managed thread pools (dev-values, etc.)
        #    ThreadManager.shutdown() also does this via aboutToQuit,
        #    but belt-and-suspenders in case ordering varies.
        from lightfall.utils.threads import ManagedThreadPool

        ManagedThreadPool.shutdown_all(wait=False)
        logger.debug("Managed thread pools shut down")

        # 5. Stop caproto's user-callback thread pools. Each connected circuit
        #    owns a non-daemon ThreadPoolExecutor whose workers concurrent.futures
        #    joins via an atexit hook — a callback in flight there stalls exit
        #    (the reason the watchdog above exists). Draining them (no socket
        #    teardown) lets exit proceed and cannot trigger the socket-teardown
        #    crash a full Context.disconnect() was blamed for. That fuller
        #    teardown — which also stops caproto's selector/circuit threads
        #    before finalization — is opt-in via LIGHTFALL_CAPROTO_DISCONNECT=1
        #    so we can verify whether it actually crashes (and whether it fixes
        #    the finalization-time access violation).
        try:
            from lightfall.utils.caproto_shutdown import (
                disconnect_context,
                drain_callback_executors,
                get_caproto_context,
            )

            _ctx = get_caproto_context()
            if _ctx is None:
                logger.debug("No caproto context to stop")
            elif os.environ.get("LIGHTFALL_CAPROTO_DISCONNECT") == "1":
                logger.info("Disconnecting caproto context (full teardown)")
                disconnect_context(_ctx)
            else:
                n = drain_callback_executors(_ctx)
                logger.debug("Drained {} caproto user-callback executor(s)", n)
        except Exception as e:
            logger.warning("caproto shutdown step failed: {}", e)

        # 6. Give the Claude workers signalled in 0a the time left before the
        #    watchdog (keeping a 1 s margin) to finish disconnecting. One
        #    shared deadline, never a per-worker join; a worker that is
        #    still busy is abandoned, as before.
        if _claude_workers:
            try:
                _budget_ms = int((4.0 - (_time.monotonic() - _cleanup_started)) * 1000)
                if not _claude_agent_mod.wait_for_workers(_claude_workers, min(_budget_ms, 3000)):
                    logger.info("Claude workers still disconnecting; abandoning them")
            except Exception:
                pass

        # Log remaining threads so we can see what's blocking exit
        _log_active_threads("post-cleanup")
        sys.stderr.flush()
        sys.stdout.flush()

    QCoreApplication.instance().aboutToQuit.connect(_cleanup_on_exit)

    # Schedule startup timeline finish 5 s after entering the event loop so
    # post-login background plugin waves and device startup are captured.
    if startup_timeline.enabled():
        from pathlib import Path as _Path

        from PySide6.QtCore import QTimer as _StartupQTimer

        diag_dir = _diag_dir or (_Path.cwd() / "logs" / "diagnostics")
        # Long enough to cover the post-login plugin wave and the proactive
        # panel builds, which run on the GUI thread after the window is up.
        settle_s = float(os.environ.get("LIGHTFALL_STARTUP_PROFILE_SECONDS", "30") or 30)
        _StartupQTimer.singleShot(int(settle_s * 1000), lambda: startup_timeline.finish(diag_dir))
        startup_timeline.start_stall_monitor()
        startup_timeline.mark("event_loop_enter")

    # Run the application
    code = app.run()

    # A restart (e.g. to switch an exclusive device backend on or off) starts
    # the new process only after this one has quit and cleaned up.
    from lightfall.utils.restart import relaunch_if_requested

    relaunch_if_requested()
    return code


def cli() -> None:
    """Entry point for console scripts.

    This wrapper ensures the process exit code is set correctly
    when running via installed entry points (e.g., `ncs` command).
    """
    sys.exit(main())


if __name__ == "__main__":
    cli()
