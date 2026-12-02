"""The Run tab: what the running story is doing, as it happens."""

from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

MAX_LINES = 2000


def _short(value: Any, n: int = 80) -> str:
    text = value if isinstance(value, str) else str(value)
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _tool_line(who: str, e: dict) -> str:
    tool = e.get("tool", "?")
    args = e.get("input")
    if isinstance(args, str):
        try:
            import json

            args = json.loads(args)
        except ValueError:
            args = {}
    args = args if isinstance(args, dict) else {}
    if tool == "ui_act":
        target = args.get("target") or args.get("ref") or args.get("name") or ""
        if isinstance(target, dict):
            target = target.get("name") or target.get("role") or target
        value = args.get("value")
        detail = f"{args.get('action', '')} {_short(target, 40)!r}"
        if value not in (None, ""):
            detail += f" = {_short(value, 30)!r}"
        return f"{who}: {detail}"
    if tool in ("ui_snapshot", "screenshot"):
        scope = args.get("scope")
        return f"{who}: looks at the window" + (f" ({scope})" if scope else "")
    if tool == "ui_wait":
        return f"{who}: waits for {_short(args.get('for') or args.get('condition') or args, 50)}"
    return f"{who}: {tool} {_short(args, 50) if args else ''}".rstrip()


def format_event(e: dict) -> str | None:
    """One timeline line for a trace event (None for events not worth a line)."""
    kind = e.get("kind", "")
    t = f"{float(e.get('t', 0)):7.1f}s  "
    if kind in ("actor_tool", "assistant_tool"):
        return t + _tool_line("actor" if kind == "actor_tool" else "assistant", e)
    if kind in ("actor_text", "assistant_text"):
        return t + ("actor" if kind == "actor_text" else "assistant") + " says: " + _short(
            e.get("text", ""), 140)
    if kind == "device_change":
        return t + f"{e.get('name')}: {e.get('old')} → {e.get('new')}"
    if kind == "run_start":
        return t + f"run started: {e.get('plan')} ({str(e.get('uid', ''))[:8]})"
    if kind == "run_stop":
        return t + f"run finished: {e.get('exit_status')} ({str(e.get('uid', ''))[:8]})"
    if kind == "toast":
        return t + f"notification: {_short(e.get('title', ''), 60)}"
    if kind in ("dialog_opened", "dialog_closed"):
        return t + f"{'opened' if kind == 'dialog_opened' else 'closed'}: {e.get('name')}"
    if kind in ("operator", "question"):
        return t + f"{kind}: {_short(e.get('text', ''), 120)}"
    return None


class RunView(QWidget):
    abort_requested = Signal()
    resume_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        self.header = QLabel("No story is running.")
        self.header.setWordWrap(True)
        lay.addWidget(self.header)
        self.timeline = QListWidget()
        self.timeline.setAccessibleName("Story timeline")
        lay.addWidget(self.timeline, 1)
        row = QHBoxLayout()
        self.resume_button = QPushButton("Resume")
        self.resume_button.setAccessibleName("Resume story")
        self.abort_button = QPushButton("Abort story")
        self.abort_button.setAccessibleName("Abort story")
        self.abort_button.setMinimumHeight(32)
        row.addStretch(1)
        row.addWidget(self.resume_button)
        row.addWidget(self.abort_button)
        lay.addLayout(row)
        self.abort_button.clicked.connect(self.abort_requested)
        self.resume_button.clicked.connect(self.resume_requested)
        self.run: Any = None
        self.stage = ""
        self._t0 = 0.0
        self._index = 0
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh_header)
        self._set_active(False)

    def attach(self, run: Any) -> None:
        self.run = run
        self.timeline.clear()
        self._t0 = time.monotonic()
        self._index = 0
        run.stage_changed.connect(self._on_stage)
        run.trace_started.connect(self._on_trace)
        run.all_finished.connect(lambda _s: self._set_active(False))
        self._set_active(True)
        self._refresh_header()

    def _on_trace(self, trace: Any) -> None:
        from lightfall.utils.threads import invoke_in_main_thread

        self._index += 1
        self.add_line(f"— run {self._index} of {self.run.repeat} —")
        trace.add_listener(lambda e: invoke_in_main_thread(self.add_event, e))

    def add_event(self, e: dict) -> None:
        line = format_event(e)
        if line:
            self.add_line(line)

    def add_line(self, text: str) -> None:
        self.timeline.addItem(text)
        while self.timeline.count() > MAX_LINES:
            self.timeline.takeItem(0)
        self.timeline.scrollToBottom()

    def _on_stage(self, stage: str) -> None:
        self.stage = stage
        self._refresh_header()

    def _set_active(self, active: bool) -> None:
        self.abort_button.setEnabled(active)
        self.resume_button.setEnabled(False)
        if active:
            self._timer.start()
        else:
            self._timer.stop()
            self._refresh_header()

    def _refresh_header(self) -> None:
        from lightfall.ui.surface import act as surface_act

        if self.run is None:
            self.header.setText("No story is running.")
            return
        paused = bool(surface_act.paused()) and self._timer.isActive()
        self.resume_button.setEnabled(paused)
        elapsed = int(time.monotonic() - self._t0)
        status = "finished" if not self._timer.isActive() else (self.stage or "starting")
        self.header.setText(
            f"<b>{self.run.story.title}</b> — run {max(1, self._index)} of {self.run.repeat} — "
            f"{status}{'  ·  PAUSED' if paused else ''} — {elapsed // 60}:{elapsed % 60:02d}")
