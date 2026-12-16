"""Adaptive experiment plan — coordinates with Tsuchinoko over NATS.

Tsuchinoko sends measurement targets via NATS; this plan measures them
and signals back when each point is done. The plan opens a bluesky run at
start and closes it when stopped (via UI stop button or timeout).

See: docs/superpowers/specs/2026-04-12-plan-ui-adaptive-plan-design.md
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Generator
from typing import TYPE_CHECKING, Annotated, Any

from bluesky import plan_stubs as bps
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton

from lightfall.acquire.plan_ui import PlanState, PlanUI, plan_with_ui
from lightfall.ui.annotations import DeviceFilter
from lightfall.utils.logging import logger

if TYPE_CHECKING:
    Motor = Any
    Detector = Any
else:
    Motor = Any
    Detector = Any


class AdaptivePlanState(PlanState):
    """State specific to the adaptive experiment plan."""

    iteration_changed = Signal(int)
    targets_received = Signal(int)

    current_iteration: int = 0


# Module-level singleton — shared between plan and UI
_state = AdaptivePlanState()


class AdaptiveExperimentPanel(PlanUI):
    """UI for the adaptive experiment plan.

    Reads state from the module-level _state instance.
    """

    def __init__(self, parent=None):
        super().__init__(parent)

        # Status labels
        self._iteration_label = QLabel("Iteration: 0")
        self._targets_label = QLabel("Last batch: 0")
        self._status_label = QLabel("Status: waiting for targets")

        # Control buttons
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.clicked.connect(self._on_stop_clicked)

        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setCheckable(True)
        self._pause_btn.toggled.connect(self._on_pause_toggled)

        # Layout
        button_row = QHBoxLayout()
        button_row.addWidget(self._stop_btn)
        button_row.addWidget(self._pause_btn)
        button_row.addStretch()

        self._layout.addWidget(self._iteration_label)
        self._layout.addWidget(self._targets_label)
        self._layout.addWidget(self._status_label)
        self._layout.addLayout(button_row)
        self._layout.addStretch()

        # Connect to module-level state
        _state.iteration_changed.connect(self._on_iteration_changed)
        _state.targets_received.connect(self._on_targets_received)
        _state.status_changed.connect(self._on_status_changed)

    def _on_iteration_changed(self, i: int) -> None:
        self._iteration_label.setText(f"Iteration: {i}")

    def _on_targets_received(self, n: int) -> None:
        self._targets_label.setText(f"Last batch: {n}")

    def _on_status_changed(self, msg: str) -> None:
        self._status_label.setText(f"Status: {msg}")

    def _on_stop_clicked(self) -> None:
        _state.stop_requested = True
        self._stop_btn.setEnabled(False)
        self._status_label.setText("Status: stopping\u2026")

    def _on_pause_toggled(self, checked: bool) -> None:
        _state.pause_requested = checked
        self._pause_btn.setText("Resume" if checked else "Pause")


class TiledKeyUnavailable(RuntimeError):
    """No usable Lightfall Tiled session key: Tsuchinoko could not read the run."""


def _require_tiled_key(timeout: float) -> Any:
    """Return the cached Tiled session key, or raise TiledKeyUnavailable.

    Without a key Tsuchinoko falls back to an interactive device-code login it
    cannot complete, and gets 401s reading the run. Fail before the run opens.
    Warns when the key expires within ``timeout`` seconds (the idle window for
    targets): the experiment can outlive it.
    """
    from datetime import UTC, datetime, timedelta

    from lightfall.auth.session import SessionManager

    sm = SessionManager.get_instance()
    with sm._keys_lock:
        cached = sm._service_keys.get("tiled")
    if cached is None:
        raise TiledKeyUnavailable(
            "adaptive_experiment needs a Lightfall Tiled session key, and none is cached "
            "(sign in to Lightfall, with Tiled enabled, before starting). Tsuchinoko reads "
            "the run from Tiled with it."
        )
    if cached.is_expired:
        raise TiledKeyUnavailable(
            f"adaptive_experiment: the Tiled session key (first_eight={cached.first_eight}) "
            f"expired at {cached.expires_at.isoformat()}. Sign in to Lightfall again, "
            "then restart the experiment."
        )
    if cached.expires_at is not None:
        remaining = cached.expires_at - datetime.now(UTC)
        if remaining < timedelta(seconds=timeout):
            logger.warning(
                "adaptive_experiment: Tiled session key first_eight={} expires in {:.0f} s "
                "(at {}), sooner than the {:.0f} s target timeout; Tsuchinoko will lose "
                "access to the run then. Sign in again for a fresh key.",
                cached.first_eight, remaining.total_seconds(),
                cached.expires_at.isoformat(), timeout,
            )
    return cached


def _get_tiled_credentials() -> tuple[str, str | None, str | None]:
    """Pull Tiled URL, API key, and proxy URL from Lightfall services.

    The API key is the Lightfall-minted Tiled session key sourced from
    :class:`SessionManager`'s per-service cache.

    Returns:
        (tiled_url, tiled_api_key, proxy_url) — any may be empty/None.
    """
    tiled_url = ""
    tiled_api_key: str | None = None
    proxy_url = None

    try:
        from lightfall.core.services import ServiceRegistry
        from lightfall.services.tiled_service import TiledService
        registry = ServiceRegistry.get_instance()
        ts = registry.get(TiledService, None)
        if ts and ts.config:
            tiled_url = ts.config.url or ""
    except Exception:
        pass

    try:
        from lightfall.auth.session import SessionManager
        # get_minted_key (not get_api_key) leases the key: Tsuchinoko holds it for
        # the run, so an app exit must not revoke it (revoke_unleased_service_keys).
        minted = SessionManager.get_instance().get_minted_key("tiled")
        tiled_api_key = minted.secret if minted is not None else None
    except Exception:
        pass

    # Delegate proxy resolution to ProxySettingsProvider (same as TiledService)
    # so the plan is consistent with all other Tiled consumers in Lightfall and
    # never sends a proxy URL that isn't actually running.
    try:
        from lightfall.ui.preferences.proxy_settings import ProxySettingsProvider
        if tiled_url:
            proxy_url = ProxySettingsProvider.should_use_proxy_for_url(tiled_url)
    except Exception:
        pass

    return tiled_url, tiled_api_key, proxy_url


def _get_lightfall_prefix() -> str:
    """Pull the NATS topic prefix from Lightfall's IPCService."""
    try:
        from lightfall.ipc.service import get_ipc_service
        ipc = get_ipc_service()
        if ipc and ipc._topic_prefix:
            return ipc._topic_prefix
    except Exception:
        pass
    return ""


@plan_with_ui(AdaptiveExperimentPanel)
def adaptive_experiment(
    detectors: Annotated[list[Detector], DeviceFilter(category="detector")],
    motors: Annotated[list[Motor], DeviceFilter(category="motor")],
    exhaust_first: bool = False,
    timeout: float = 300.0,
    poll_interval: float = 0.1,
) -> Generator[Any, Any, Any]:
    """GP-driven adaptive measurement plan.

    Waits for measurement targets from Tsuchinoko via NATS, executes them,
    and signals back when each point is measured. Opens a single bluesky
    Run for the entire experiment.

    Tiled credentials and Lightfall's NATS prefix are pulled automatically
    from Lightfall's services and forwarded to Tsuchinoko via the
    ``bind_run`` NATS handshake.

    Args:
        detectors: Detectors to read at each target.
        motors: Motors to move. Target tuples align with motor order.
        exhaust_first: If True, measure all targets in a batch before
            publishing adaptive.measured. If False (default), publish after
            each measurement so Tsuchinoko can update its GP per-point.
        timeout: Seconds to wait for new targets before aborting.
        poll_interval: Seconds between NATS queue polls.

    Yields:
        Bluesky plan messages.
    """
    from lightfall.acquire.nats_bridge import NATSPlanBridge
    from lightfall.ipc.service import get_ipc_service

    # Reset module-level state for this run
    _state.stop_requested = False
    _state.pause_requested = False
    _state.current_iteration = 0

    ipc = get_ipc_service()
    if ipc is None:
        raise RuntimeError("NATS not available \u2014 adaptive plan requires IPC")

    _require_tiled_key(timeout)

    lightfall_prefix = _get_lightfall_prefix()
    experiment_id = str(uuid.uuid4())

    bridge = NATSPlanBridge(ipc)
    bridge.subscribe("tsuchinoko.targets")

    try:
        # Populate hints.dimensions so downstream viz (e.g.
        # AdaptiveHeatmap measurement overlay) can locate the motor
        # fields in the primary stream.
        # hints["fields"] can be present-but-empty (e.g. plain Signals),
        # so `or [name]` — a .get() default alone never triggers on [].
        dim_hints = [
            ([(m.hints.get("fields") or [m.name])[0]], "primary")
            for m in motors
        ]
        md = {
            "tsuchinoko": {"experiment_id": experiment_id},
            "hints": {"dimensions": dim_hints},
        }
        run_uid = yield from bps.open_run(md=md)

        # Pull Tiled credentials from Lightfall and forward to Tsuchinoko.
        # NOTE: payload field renamed auth_token → tiled_api_key as part of
        # Lightfall Auth v2. Tsuchinoko-side cutover is committed at 817408d on
        # the Lightfall-refactor branch; adaptive jobs work once both sides deploy.
        tiled_url, tiled_api_key, proxy_url = _get_tiled_credentials()
        bridge.publish("tsuchinoko.experiment.bind_run", {
            "run_uid": run_uid,
            "tiled_url": tiled_url,
            "tiled_api_key": tiled_api_key,
            "proxy_url": proxy_url,
            "lightfall_prefix": lightfall_prefix,
            "motor_names": [m.name for m in motors],
            "detector_name": (
                (detectors[0].hints.get("fields") or [detectors[0].name])[0]
                if detectors else "det"
            ),
        })
        # Brief pause for Tsuchinoko to process bind_run before we proceed
        yield from bps.sleep(0.5)

        deadline = time.monotonic() + timeout

        while not _state.stop_requested:
            while _state.pause_requested and not _state.stop_requested:
                yield from bps.sleep(poll_interval)

            msg = bridge.try_get("tsuchinoko.targets")
            if msg is None:
                if time.monotonic() > deadline:
                    _state.status_changed.emit("Timeout waiting for targets")
                    logger.warning("adaptive_experiment: timeout")
                    break
                yield from bps.sleep(poll_interval)
                continue

            targets = msg.get("targets", [])
            iteration = msg.get("iteration", _state.current_iteration + 1)
            _state.current_iteration = iteration
            _state.iteration_changed.emit(iteration)
            _state.targets_received.emit(len(targets))

            for target in targets:
                if _state.stop_requested:
                    break
                # Interleave motors and target values for bps.mv
                args: list[Any] = []
                for motor, value in zip(motors, target, strict=False):
                    args.append(motor)
                    args.append(value)
                yield from bps.mv(*args)
                yield from bps.trigger_and_read(list(motors) + list(detectors), name="primary")

                if not exhaust_first:
                    bridge.publish(f"{lightfall_prefix}.adaptive.measured", {
                        "iteration": iteration,
                        "n_new_points": 1,
                    })

            if exhaust_first and not _state.stop_requested:
                bridge.publish(f"{lightfall_prefix}.adaptive.measured", {
                    "iteration": iteration,
                    "n_new_points": len(targets),
                })

            deadline = time.monotonic() + timeout

        yield from bps.close_run()
    finally:
        bridge.cleanup()
