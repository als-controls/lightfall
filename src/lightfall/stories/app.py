"""SimApp: the real Lightfall main window, headless, on the COSMIC sim beamline.

Built from the same setup steps ``lightfall.main.main()`` runs, minus the login screen,
the device-row startup (the sim's mock catalog is used instead) and Sentry. The window is
shown offscreen so the agent UI surface sees and operates it as in the app.

Isolation: a story run must not reach shared services. The logbook client writes to a
database in the run's work directory and never syncs; scoped settings are disabled;
telemetry exporters are off. Tiled is the sim environment's throwaway local server.
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from lightfall.utils.logging import logger

_ISOLATION_ENV = {
    "QT_QPA_PLATFORM": "offscreen",
    "LIGHTFALL_SCOPES_DISABLED": "1",
    "OPHYD_CONTROL_LAYER": "dummy",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_LOGS_EXPORTER": "none",
    "OTEL_TRACES_EXPORTER": "none",
}

#: A story launched from inside a Claude Code session must not hand that session's state
#: to its agents (task list, messaging socket, session id). Auth and provider choice stay.
_KEEP_CLAUDE_ENV = {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                    "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_GIT_BASH_PATH"}


def _inherited_session_env() -> list[str]:
    return [k for k in os.environ
            if (k == "CLAUDECODE" or k.startswith(("CLAUDE_CODE_", "CLAUDE_PID", "CLAUDE_EFFORT",
                                                    "CLAUDE_AGENT_SDK")))
            and k not in _KEEP_CLAUDE_ENV]


class SimApp:
    """Context manager: ``with SimApp(seed="a") as sim: sim.window, sim.env``."""

    def __init__(self, seed: str | None = None, role: str = "user",
                 workdir: Path | None = None, size: tuple[int, int] = (1600, 1000),
                 boot_timeout_s: float = 180.0) -> None:
        self.seed = seed
        self.role = None if role == "guest" else role
        self.workdir = Path(workdir or tempfile.mkdtemp(prefix="lightfall-story-"))
        self.size = size
        self.boot_timeout_s = boot_timeout_s
        self.window: Any = None
        self.env: Any = None
        #: The simulated ring current (mA); a ``beam_dump`` fault sets it to 0.
        self.ring_ma = 500.0
        self.app: Any = None
        self._saved_env: dict[str, str | None] = {}

    # --- lifecycle ---------------------------------------------------------------------
    def __enter__(self) -> SimApp:
        for k, v in _ISOLATION_ENV.items():
            self._saved_env[k] = os.environ.get(k)
            os.environ[k] = v
        for k in _inherited_session_env():
            self._saved_env[k] = os.environ.pop(k)
        # "My stories" in the Stories panel: this run's folder, never the user's own.
        self._saved_env["LIGHTFALL_STORIES_DIR"] = os.environ.get("LIGHTFALL_STORIES_DIR")
        os.environ["LIGHTFALL_STORIES_DIR"] = str(self.workdir / "my-stories")
        try:
            self._boot()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def _boot(self) -> None:
        from lightfall import main as lf_main
        from lightfall.config.manager import ConfigManager
        from lightfall.core.application import LFApplication
        from lightfall.eval.environment import SimEnvironment

        self.app = LFApplication.get_instance()
        self.app.initialize(log_level="INFO")
        config = self.app.services.get(ConfigManager)
        lf_main._setup_services(self.app, config)
        self._isolate_logbook()
        self._isolate_beam_status()
        lf_main._setup_agent_specs()

        # Devices (mock COSMIC catalog), engine + engine guard, local Tiled, sign-in.
        self.env = SimEnvironment(seed=self.seed, workdir=self.workdir / "sim", role=self.role)
        self.env.__enter__()
        self._register_plans()

        lf_main._setup_plugins(self.app)
        from lightfall.plugins import PluginLoader
        from lightfall.ui import LFMainWindow

        window = LFMainWindow()
        window.set_config_manager(config)
        self.app.set_main_window(window)
        window.set_engine(self.env.engine)
        self.window = window

        done = {"flag": False}
        loader = self.app.services.get(PluginLoader, None)

        def on_wave_done(successful: int, failed: int) -> None:
            window._on_plugin_loading_complete(successful, failed)
            done["flag"] = True

        if loader is not None:
            loader.loading_complete.connect(on_wave_done)
            loader.start_loading()
        else:
            on_wave_done(0, 0)

        window.resize(*self.size)
        window.show()
        if not self.pump(lambda: done["flag"], self.boot_timeout_s):
            raise TimeoutError("the plugin wave did not finish; the main window is incomplete")
        self.pump(lambda: False, 1.0)  # let panels settle

        from lightfall.ui.toast import ToastManager

        ToastManager.get_instance().set_parent_widget(window)
        logger.info("SimApp ready: seed={} role={} workdir={}", self.seed, self.role or "guest",
                    self.workdir)

    #: Any client that still asks for the logbook URL gets a closed local port.
    _DEAD_URL = "http://127.0.0.1:9"

    def _isolate_logbook(self) -> None:
        from lightfall.logbook import url as logbook_url
        from lightfall.logbook.client import LogbookClient

        self._saved_logbook_url = logbook_url.get_logbook_base_url
        logbook_url.get_logbook_base_url = lambda: self._DEAD_URL
        client = LogbookClient.get_instance()
        client._db_path = self.workdir / "logbook.db"  # never the user's ~/.lightfall db

        def offline_prefs() -> None:  # init() reloads these from preferences otherwise
            client._server_url = None
            client._offline_only = True

        client._load_preferences = offline_prefs
        offline_prefs()

    def _isolate_beam_status(self) -> None:
        """The sim beamline sits on a simulated ring: a steady 500 mA beam, never the
        facility's live status (a real shutdown would tell the assistant there is no beam)."""
        from datetime import datetime

        from lightfall.services.als_beam_status import ALSBeamData, ALSBeamStatusService

        def fetch(_service: Any) -> ALSBeamData:
            return ALSBeamData(beam_current=self.ring_ma, beam_available=self.ring_ma > 1.0, beam_energy=1.9,
                               lifetime=10.0, x_rms=1.0, y_rms=1.0,
                               comment="Simulated ring (story run)", timestamp=datetime.now())

        self._saved_beam_fetch = ALSBeamStatusService._fetch_beam_status
        ALSBeamStatusService._fetch_beam_status = fetch

    def _register_plans(self) -> None:
        from lightfall.acquire.plans import UserPlanService
        from lightfall.acquire.plans.registry import get_registry

        services = self.app.services
        registry = get_registry()
        services.register_instance(type(registry), registry)
        services.register_instance(type(self.env.engine), self.env.engine)
        service = UserPlanService.get_instance()
        service.load_all_plans()
        services.register_instance(UserPlanService, service)

    def __exit__(self, *exc: Any) -> None:
        try:
            if self.window is not None:
                self.window.close()
                self.pump(lambda: False, 0.3)
        except Exception:  # noqa: BLE001
            logger.debug("SimApp: window close failed", exc_info=True)
        try:
            if self.env is not None:
                self.env.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            logger.debug("SimApp: sim environment close failed", exc_info=True)
        saved_url = getattr(self, "_saved_logbook_url", None)
        if saved_url is not None:
            from lightfall.logbook import url as logbook_url

            logbook_url.get_logbook_base_url = saved_url
        saved_fetch = getattr(self, "_saved_beam_fetch", None)
        if saved_fetch is not None:
            from lightfall.services.als_beam_status import ALSBeamStatusService

            ALSBeamStatusService._fetch_beam_status = saved_fetch
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # --- helpers -----------------------------------------------------------------------
    def pump(self, condition: Callable[[], bool], timeout_s: float) -> bool:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        deadline = time.monotonic() + timeout_s
        while not condition() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        return condition()
