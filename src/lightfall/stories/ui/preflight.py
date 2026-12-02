"""The preflight dialog before a live story run (spec §10.1): the hardware warning, what
will run, and the person's go-ahead. Opened with ``open()``, never ``exec()``."""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

WARNING = ("This story drives the live window. It can move any hardware that is not "
           "disabled.")


def estimated_cost(story_hash: str, results_root: Path) -> float | None:
    """Median cost per run of earlier results of this story (same file hash), or None."""
    costs: list[float] = []
    for f in results_root.glob("*/result.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        runs = data.get("runs") or []
        if not runs or runs[0].get("hash") != story_hash or not data.get("total"):
            continue
        costs.append(float(data.get("cost_usd") or 0.0) / int(data["total"]))
    return statistics.median(costs) if costs else None


def _agent_rows(story, inject: bool) -> list[tuple[str, str]]:
    from lightfall.agents.registry import AgentSpecRegistry
    from lightfall.agents.session_settings import resolve

    roles = [("assistant", story.agents.assistant)] if inject else [("actor", story.agents.actor)]
    if story.expect:
        roles.append(("verifier", story.agents.verifier))
    rows = []
    for role, name in roles:
        spec = AgentSpecRegistry.get_instance().get(name)
        if spec is None:
            rows.append((role, f"{name} — not found"))
            continue
        r = resolve(spec, max_turns=story.max_turns if role == "assistant" else None)
        rows.append((role, f"{name}: {r.backend}, model {r.model or 'default'} "
                           f"(from {r.source.get('model', '?')})"))
    return rows


class PreflightDialog(QDialog):
    """Emits ``confirmed(repeat, checkpoint)`` on Run."""

    confirmed = Signal(int, bool)

    def __init__(self, story, story_path: Path, *, host_label: str, inject: bool = False,
                 results_root: Path | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        from lightfall.stories.model import story_hash
        from lightfall.stories.runner import RESULTS_ROOT

        self.setWindowTitle(f"Run story: {story.title}")
        lay = QVBoxLayout(self)

        warning = QLabel(f"<b>{WARNING}</b>")
        warning.setWordWrap(True)
        lay.addWidget(warning)
        backend = QLabel(f"Backend: {host_label}. Disable devices you do not want touched "
                         "in Settings → Devices before you run.")
        backend.setWordWrap(True)
        lay.addWidget(backend)

        what = QGroupBox("What will run")
        form = QFormLayout(what)
        form.addRow("File:", QLabel(story_path.name))
        touches = story.touches.devices + story.touches.plans
        self.touches_label = QLabel(", ".join(touches) + "  (the author expects these; "
                                    "not a limit)" if touches else "not declared")
        self.touches_label.setWordWrap(True)
        form.addRow("Expected to use:", self.touches_label)
        for role, text in _agent_rows(story, inject):
            form.addRow(f"{role.capitalize()}:", QLabel(text))
        self.repeat = QSpinBox()
        self.repeat.setAccessibleName("Repeat")
        self.repeat.setRange(1, 50)
        self.repeat.setValue(story.repeat)
        form.addRow("Runs:", self.repeat)
        cost = estimated_cost(story_hash(story_path), results_root or RESULTS_ROOT)
        self.cost_label = QLabel(f"about ${cost:.2f} per run" if cost is not None
                                 else "unknown (first run)")
        form.addRow("Estimated cost:", self.cost_label)
        lay.addWidget(what)

        self.checkpoint = QCheckBox("Take a checkpoint first (offer to restore it afterwards; "
                                    "restore it between runs)")
        self.checkpoint.setChecked(True)
        lay.addWidget(self.checkpoint)
        note = QLabel("Using the mouse or keyboard in the window pauses the run. "
                      "Abort with the banner button or Ctrl+Shift+Q.")
        note.setWordWrap(True)
        lay.addWidget(note)

        buttons = QDialogButtonBox()
        self.run_button = buttons.addButton("Run", QDialogButtonBox.ButtonRole.AcceptRole)
        self.cancel_button = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.run_button.clicked.connect(self._on_run)
        self.cancel_button.clicked.connect(self.reject)
        lay.addWidget(buttons)

    def _on_run(self) -> None:
        self.accept()
        self.confirmed.emit(self.repeat.value(), self.checkpoint.isChecked())


def describe(dialog: PreflightDialog) -> dict[str, Any]:
    """The dialog's main fields, for tests."""
    return {"touches": dialog.touches_label.text(), "cost": dialog.cost_label.text(),
            "repeat": dialog.repeat.value(), "checkpoint": dialog.checkpoint.isChecked()}
