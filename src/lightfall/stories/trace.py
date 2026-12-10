"""The event trace of a story run: what the actor, the assistant, the engine and the
devices did, in order. Streamed to ``trace.jsonl``; read by checks and the verifier.

Event kinds:
    actor_tool / actor_result / actor_text, assistant_tool / assistant_result /
    assistant_text, assistant_subagent_result, operator, question, run_start / run_stop,
    device_change, toast, dialog_opened / dialog_closed, note

A subagent the assistant starts (the Agent/Task tool) is part of the assistant: its tool
calls are ``assistant_tool`` events with ``via`` set to the subagent, so checks such as
``never: assistant_tool:...`` cover it, and its report back is
``assistant_subagent_result``.
"""

from __future__ import annotations

import fnmatch
import json
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer

from lightfall.utils.logging import logger

MAX_TEXT = 2000


def _short(value: Any, limit: int = MAX_TEXT) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    try:
        text = json.dumps(value, default=str)
    except Exception:  # noqa: BLE001
        text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


class Trace:
    def __init__(self, path: Path | None = None) -> None:
        self.t0 = time.monotonic()
        self.events: list[dict] = []
        self._lock = threading.Lock()
        self._fh = open(path, "w", encoding="utf-8") if path else None  # noqa: SIM115
        self.path = path
        self._listeners: list = []

    def add_listener(self, fn) -> None:
        """Call *fn(event)* for every event added from now on, on the adding thread."""
        self._listeners.append(fn)

    def add(self, kind: str, **fields: Any) -> dict:
        event = {"t": round(time.monotonic() - self.t0, 3), "kind": kind,
                 **{k: _short(v) for k, v in fields.items()}}
        with self._lock:
            self.events.append(event)
            if self._fh is not None:
                self._fh.write(json.dumps(event, default=str) + "\n")
                self._fh.flush()
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - a viewer must never break the trace
                logger.debug("trace listener failed", exc_info=True)
        return event

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def query(self, kind: str | None = None, contains: str | None = None,
              since: float | None = None, limit: int = 200) -> list[dict]:
        out = []
        for e in self.events:
            if kind and not fnmatch.fnmatchcase(e["kind"], kind):
                continue
            if since is not None and e["t"] < since:
                continue
            if contains and contains.casefold() not in json.dumps(e, default=str).casefold():
                continue
            out.append(e)
        return out[-limit:]


# --- recorders ---------------------------------------------------------------------------

def attach_engine(trace: Trace):
    """Record run start/stop documents from the shared RunEngine. Returns a function
    that detaches the recorder (live runs must; a headless process just exits)."""
    from lightfall.acquire import get_run_engine

    def on_doc(name: str, doc: dict) -> None:
        if name == "start":
            trace.add("run_start", uid=doc.get("uid"), plan=doc.get("plan_name"),
                      submitted_by=doc.get("submitted_by"),
                      motors=doc.get("motors"), detectors=doc.get("detectors"))
        elif name == "stop":
            trace.add("run_stop", uid=doc.get("run_start"),
                      exit_status=doc.get("exit_status"), reason=doc.get("reason") or None)

    engine = get_run_engine()
    engine.sigDocumentYield.connect(on_doc)

    def detach() -> None:
        try:
            engine.sigDocumentYield.disconnect(on_doc)
        except (RuntimeError, TypeError):
            pass

    return detach


SUBAGENT_TEXT_MAX = 4000


def attach_agent(trace: Trace, agent: Any, role: str) -> None:
    """Record an agent's tool calls, results and final texts as ``<role>_*`` events."""
    pending: list[str] = []
    subagents: dict[str, str] = {}  # Agent/Task call id -> label

    def on_tool(name: str, tool_input: dict) -> None:
        on_tool_detail(name, tool_input, "", "")

    def on_tool_detail(name: str, tool_input: dict, call_id: str, parent: str) -> None:
        pending.append(name)
        extra = {}
        if parent:
            extra["via"] = subagents.get(parent, "subagent")
        if name in ("Agent", "Task") and call_id and isinstance(tool_input, dict):
            subagents[call_id] = str(tool_input.get("subagent_type") or "general-purpose")
        trace.add(f"{role}_tool", tool=name.split("__")[-1], full_name=name, input=tool_input,
                  **extra)

    def on_subagent_result(call_id: str, text: str, is_error: bool) -> None:
        trace.add(f"{role}_subagent_result", subagent=subagents.get(call_id, "subagent"),
                  text=text[:SUBAGENT_TEXT_MAX], is_error=is_error)

    def on_result(_id: str, payload: dict) -> None:
        name = pending.pop(0) if pending else "?"
        is_error = bool(isinstance(payload, dict) and payload.get("is_error"))
        trace.add(f"{role}_result", tool=name.split("__")[-1], is_error=is_error,
                  output=payload)

    def on_text(text: str) -> None:
        if text:
            trace.add(f"{role}_text", text=text)

    def on_turn(info: dict) -> None:
        # The Claude Code worker streams text as partial deltas and emits neither
        # message_received nor tool_result; each turn's final text arrives here.
        if info.get("text"):
            trace.add(f"{role}_text", text=str(info["text"]))

    if hasattr(agent, "tool_call_detail"):
        agent.tool_call_detail.connect(on_tool_detail)
    else:
        agent.tool_called.connect(on_tool)
    if hasattr(agent, "subagent_result"):
        agent.subagent_result.connect(on_subagent_result)
    agent.tool_result.connect(on_result)    # agy backend; not emitted by Claude Code
    agent.message_received.connect(on_text)  # agy backend; not emitted by Claude Code
    agent.result_received.connect(on_turn)


class StatePoller(QObject):
    """Polls devices, toasts and top-level dialogs on the GUI thread.

    Polling (not subscriptions) so it sees changes whatever made them: a plan, a widget
    writing to a device, the actor or the assistant. Devices bound straight to PVs
    outside Lightfall's catalog are invisible here, and the report says so."""

    def __init__(self, trace: Trace, catalog: Any, interval_ms: int = 500,
                 rel_tol: float = 1e-6) -> None:
        super().__init__()
        self.trace, self.catalog, self.rel_tol = trace, catalog, rel_tol
        self._last: dict[str, Any] = self.read_devices()
        self._toast_since = time.monotonic()
        self._tops: dict[int, str] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.poll)
        self._timer.start()

    def read_devices(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, dev in (self.catalog.get_all_ophyd_devices() or {}).items():
            try:
                if hasattr(dev, "position"):
                    out[name] = float(dev.position)
                elif hasattr(dev, "state") and hasattr(dev.state, "get"):
                    out[name] = dev.state.get()
            except Exception:  # noqa: BLE001 - a device that cannot be read is skipped
                continue
        return out

    def _changed(self, old: Any, new: Any) -> bool:
        if isinstance(old, float) and isinstance(new, float):
            return abs(new - old) > self.rel_tol * max(1.0, abs(old))
        return old != new

    def poll(self) -> None:
        now = self.read_devices()
        for name, value in now.items():
            if name in self._last and self._changed(self._last[name], value):
                self.trace.add("device_change", name=name, old=self._last[name], new=value)
        self._last = now
        try:
            from lightfall.ui.toast import ToastManager

            for t in ToastManager.get_instance().recent(self._toast_since):
                self.trace.add("toast", title=t.get("title"), text=t.get("text"),
                               kind_=t.get("kind"))
            self._toast_since = time.monotonic()
        except Exception:  # noqa: BLE001
            logger.debug("trace: toast poll failed", exc_info=True)
        try:
            from lightfall.ui.surface.act import _window_label
            from lightfall.ui.surface.tree import roots

            tops = {id(w): _window_label(w) for w in roots()}
            for k, label in tops.items():
                if k not in self._tops and not label.startswith(("window", "toast")):
                    self.trace.add("dialog_opened", name=label)
            for k, label in self._tops.items():
                if k not in tops and not label.startswith(("window", "toast")):
                    self.trace.add("dialog_closed", name=label)
            self._tops = tops
        except Exception:  # noqa: BLE001
            logger.debug("trace: window poll failed", exc_info=True)

    def stop(self) -> dict[str, Any]:
        """Stop polling; one last poll; return the final device values."""
        self._timer.stop()
        self.poll()
        return dict(self._last)
