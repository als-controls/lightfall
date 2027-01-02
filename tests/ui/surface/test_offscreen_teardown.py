"""Every panel must build and tear down cleanly when built offscreen, outside
the app (no docking manager, no app-shutdown hook) — see
``lightfall.ui.surface.__main__`` for why that matters."""

import os
import subprocess
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDockWidget, QMainWindow

from lightfall.ui.surface.__main__ import (
    _load_panel_class,
    _panel_plugins,
    _shutdown_background_work,
)


def test_every_panel_builds_and_closes_offscreen(qtbot):
    """Build and close each registered panel the way the audit worker does
    (``run_removal_hooks()`` before ``close()``) and confirm no background
    work is left running afterwards — a dangling ``QThreadFuture`` or the
    Bluesky engine's queue-processor thread is what crashes the process at
    interpreter exit (see ``_shutdown_background_work``)."""
    from lightfall.utils.threads import thread_manager

    failures = []
    for entry in _panel_plugins():
        try:
            cls = _load_panel_class(entry)
            host = QMainWindow()
            dock = QDockWidget(entry.name, host)
            widget = cls()
            dock.setWidget(widget)
            host.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
            host.show()
            qtbot.waitExposed(host)
            qtbot.wait(200)
            run_removal_hooks = getattr(widget, "run_removal_hooks", None)
            if run_removal_hooks is not None:
                run_removal_hooks()
            host.close()
            host.deleteLater()
            qtbot.wait(50)
        except Exception as e:  # noqa: BLE001 - collect and keep going
            failures.append(f"{entry.name}: {type(e).__name__}: {e}")

    assert not failures, "panel(s) failed to build/close: " + "; ".join(failures)

    # Same bounded wait-then-shutdown the audit worker runs before exiting
    # (e.g. the logbook's live-update identity lookup is a blocking HTTP call
    # with a 10s timeout and no cooperative cancellation).
    _shutdown_background_work(lambda seconds: qtbot.wait(int(seconds * 1000)))
    assert not thread_manager.get_active()


def test_audit_cli_exits_cleanly():
    """``python -m lightfall.ui.surface audit`` must exit 0 with no panels
    skipped — the acceptance check for the offscreen-teardown fix."""
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("OPHYD_CONTROL_LAYER", "dummy")
    proc = subprocess.run(
        [sys.executable, "-m", "lightfall.ui.surface", "audit"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, f"audit exited {proc.returncode}; stderr tail:\n" + "\n".join(
        proc.stderr.splitlines()[-30:]
    )
    assert "<!-- audit complete -->" not in proc.stdout
