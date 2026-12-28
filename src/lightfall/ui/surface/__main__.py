"""``python -m lightfall.ui.surface audit [--panel NAME ...] [--skip NAME ...] [--out report.md]``

Builds each registered panel (from the built-in manifest and installed plugin manifests)
in its own offscreen window, audits it, and prints a Markdown report.

The panels run in a child process, isolating a report-ending crash from the parent;
the parent still judges success by the child's exit code (the completion marker in
the report is a secondary check). Each panel is torn down the same way the docking
manager tears it down in the real app (``run_removal_hooks()``), and the worker waits
for background work started during the run (the global Bluesky engine's queue
processor, any ``QThreadFuture``s) to settle before exiting, so nothing is still
running when the interpreter starts finalizing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DONE_MARKER = "<!-- audit complete -->"
DEFAULT_SKIP: tuple[str, ...] = ()
# Background work started while building panels (e.g. the logbook's live-update
# identity lookup) can take this long to settle on its own; bound the wait so a
# stuck one is merely slow, never left running at interpreter exit.
SHUTDOWN_TIMEOUT_S = 15.0


def _panel_plugins():
    from lightfall.plugins.builtin_manifest import builtin_manifest

    manifests = [builtin_manifest]
    try:
        from importlib.metadata import entry_points

        from lightfall.plugins.loader import PluginLoader

        for ep in entry_points(group=PluginLoader.ENTRY_POINT_GROUP):
            try:
                manifests.append(ep.load())
            except Exception:  # noqa: BLE001 - a broken plugin package is not our audit
                continue
    except Exception:  # noqa: BLE001
        pass
    for m in manifests:
        for entry in getattr(m, "plugins", []) or []:
            if getattr(entry, "type_name", "") == "panel":
                yield entry


def _load_panel_class(entry):
    import importlib

    module, _, attr = entry.import_path.partition(":")
    plugin = getattr(importlib.import_module(module), attr)()
    return plugin.get_panel_class()


def _worker(panels: list[str], skip: list[str], out: Path) -> None:
    """Build and audit the panels; write the report and the completion marker."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("OPHYD_CONTROL_LAYER", "dummy")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDockWidget, QMainWindow

    from lightfall.ui.surface.audit import audit_window, report

    app = QApplication.instance() or QApplication(sys.argv[:1])

    def pump(seconds: float = 0.2) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    results, failures = {}, {}
    for entry in _panel_plugins():
        if panels and entry.name not in panels:
            continue
        if not panels and entry.name in skip:
            continue
        try:
            cls = _load_panel_class(entry)
            title = getattr(getattr(cls, "panel_metadata", None), "name", entry.name)
            host = QMainWindow()
            host.setWindowTitle(f"Audit: {title}")
            dock = QDockWidget(title, host)
            widget = cls()
            dock.setWidget(widget)
            host.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
            host.resize(1200, 900)
            host.show()
            pump(0.5)
            results[title] = audit_window(host, process_events=lambda: pump(0.1))
            # Mirror the docking manager's own teardown (lightfall.ui.docking.manager)
            # so panels run the same cleanup here as in the real app, instead of
            # leaving subscriptions and timers wired to a widget that's about to
            # be deleted.
            run_removal_hooks = getattr(widget, "run_removal_hooks", None)
            if run_removal_hooks is not None:
                run_removal_hooks()
            host.close()
            host.deleteLater()
            pump(0.1)
        except Exception as e:  # noqa: BLE001 - report and carry on with the next panel
            failures[entry.name] = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"

    _shutdown_background_work(pump)
    out.write_text(report(results, failures) + "\n" + DONE_MARKER + "\n", encoding="utf-8")
    sys.stdout.flush()
    sys.stderr.flush()


def _shutdown_background_work(pump) -> None:
    """Stop or wait out background work the panels started.

    Panels built outside the app (no docking manager, no app-shutdown hook)
    can start work with no one left to stop it: the global Bluesky engine's
    queue-processor thread runs until interrupted, and some panels launch
    best-effort ``QThreadFuture`` network calls (e.g. the logbook's live-update
    identity lookup) with no cooperative cancellation. Leaving any of that
    running when the interpreter starts finalizing crashes the process
    (observed as an access violation), so stop what can be stopped and bound
    the wait for what cannot.
    """
    from lightfall.utils.threads import thread_manager

    deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
    thread_manager.cancel_all(timeout_ms=1000)
    while thread_manager.get_active() and time.monotonic() < deadline:
        pump(0.2)
    # Anything still running ignored interruption (e.g. a blocking network
    # call with no cooperative cancellation) and is abandoned, matching
    # QThreadFuture.cancel()'s own documented stance on a stuck thread.
    thread_manager.cancel_all(timeout_ms=1000)

    try:
        import lightfall.acquire.engine as engine_module

        engine = engine_module._engine
    except Exception:  # noqa: BLE001 - best effort
        engine = None
    if engine is not None and hasattr(engine, "shutdown"):
        engine.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lightfall.ui.surface")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("audit", help="list widgets the agent UI surface cannot name")
    a.add_argument("--panel", action="append", default=[], help="panel plugin name (repeatable)")
    a.add_argument("--skip", action="append", default=None,
                   help="panel plugin name to skip (repeatable; none skipped by default)")
    a.add_argument("--out", help="also write the Markdown report here")
    a.add_argument("--worker-out", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    skip = list(args.skip) if args.skip is not None else list(DEFAULT_SKIP)

    if args.worker_out:
        _worker(args.panel, skip, Path(args.worker_out))
        return 0

    with tempfile.TemporaryDirectory(prefix="lightfall-audit-") as tmp:
        report_path = Path(tmp) / "report.md"
        cmd = [sys.executable, "-m", "lightfall.ui.surface", "audit",
               "--worker-out", str(report_path)]
        for p in args.panel:
            cmd += ["--panel", p]
        for s in skip:
            cmd += ["--skip", s]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace")
        text = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
    if proc.returncode != 0 or DONE_MARKER not in text:
        sys.stderr.write(f"audit did not finish cleanly (exit {proc.returncode}):\n"
                         + "\n".join(proc.stderr.splitlines()[-30:]) + "\n")
        return 1
    text = text.replace(DONE_MARKER, "").rstrip() + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
