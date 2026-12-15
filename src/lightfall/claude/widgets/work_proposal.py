"""Inline card for a multi-step work proposal: approve once, then watch and revoke.

Three states: *pending* (the steps, the device table, Approve / Decline), *active*
(usage, time left, Revoke) and *ended* (what was used and why it ended). The content
comes from ``lightfall.agents.work_tools.inspect_envelope``; the grant from
``lightfall.agents.work_grant``.
"""
from __future__ import annotations

import html
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.theme import scaled_pt


def _num(value: Any) -> str:
    if value is None:
        return "—"
    return f"{value:.6g}" if isinstance(value, (int, float)) else str(value)


def _span(pair: Any) -> str:
    return f"{_num(pair[0])} to {_num(pair[1])}" if pair else "none reported"


class WorkProposalWidget(QFrame):
    """One proposal card. Signals carry the request id."""

    approved = Signal(str)
    declined = Signal(str, str)  # request_id, reason
    revoke_requested = Signal(str)
    expired = Signal(str)  # the active grant ran out of time

    def __init__(self, request_id: str, view: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.request_id = request_id
        self.view = view
        self.state = "pending"  # pending | approved | active | ended
        self.grant = None
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.refresh)
        self._setup_ui()
        self._style("pending")

    # --- construction ---------------------------------------------------------

    def _setup_ui(self) -> None:
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setAccessibleName("Work proposal")
        view = self.view
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        head = QHBoxLayout()
        who = html.escape(str(view.get("agent") or "The assistant"))
        self.title_label = QLabel(
            f"<b>{html.escape(str(view.get('title', '')))}</b>"
            f" <span style='font-weight:normal'>— {who} asks to do this work</span>")
        self.title_label.setTextFormat(Qt.TextFormat.RichText)
        self.title_label.setWordWrap(True)
        head.addWidget(self.title_label, 1)
        self.details_btn = QPushButton("Hide details")
        self.details_btn.setAccessibleName("Show or hide the proposal details")
        self.details_btn.setFlat(True)
        self.details_btn.clicked.connect(lambda: self.set_details_visible(
            not self.details.isVisibleTo(self)))
        self.details_btn.hide()
        head.addWidget(self.details_btn)
        layout.addLayout(head)

        self.details = QWidget()
        body = QVBoxLayout(self.details)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(4)
        summary = QLabel(str(view.get("summary", "")))
        summary.setTextFormat(Qt.TextFormat.PlainText)
        summary.setWordWrap(True)
        body.addWidget(summary)
        steps = "\n".join(f"{i}. {s}" for i, s in enumerate(view.get("steps", []), 1))
        self.steps_label = QLabel(steps)
        self.steps_label.setTextFormat(Qt.TextFormat.PlainText)
        self.steps_label.setWordWrap(True)
        self.steps_label.setAccessibleName("Steps")
        body.addWidget(self.steps_label)

        motors = view.get("motors") or []
        self.motor_table = None
        if motors:
            self.motor_table = self._table(
                "Motors that may move",
                ["Motor", "Now", "May move within", "Limits", "Largest travel", "Moves"],
                [[m["name"], _num(m.get("now")), _span((m["min"], m["max"])),
                  _span(m.get("limits")), _num(m.get("max_travel")), f"up to {m['max_moves']}"]
                 for m in motors])
            body.addWidget(self.motor_table)
        settings = view.get("settings") or []
        self.setting_table = None
        if settings:
            self.setting_table = self._table(
                "Settings that may change", ["Setting", "Now", "May be set to", "Changes"],
                [[s["name"], _num(s.get("now")), str(s.get("allowed", "")),
                  f"up to {s['max_sets']}"] for s in settings])
            body.addWidget(self.setting_table)
        lines = [f"Plan {p['plan_name']}: up to {p['max_runs']} run"
                 f"{'' if p['max_runs'] == 1 else 's'}, each checked against the motor "
                 "ranges above before it starts" for p in view.get("plans") or []]
        minutes = (view.get("envelope") or {}).get("max_minutes")
        if minutes is not None:
            lines.append(f"Time limit: {_num(minutes)} min. Ends with this turn at the latest.")
        lines.append("Anything outside this, and every other tool, still asks one call "
                     "at a time.")
        self.terms_label = QLabel("\n".join(lines))
        self.terms_label.setTextFormat(Qt.TextFormat.PlainText)
        self.terms_label.setWordWrap(True)
        body.addWidget(self.terms_label)
        warnings = view.get("warnings") or []
        self.warning_label = QLabel("\n".join(f"⚠ {w}" for w in warnings))
        self.warning_label.setTextFormat(Qt.TextFormat.PlainText)
        self.warning_label.setWordWrap(True)
        self.warning_label.setAccessibleName("Warnings")
        self.warning_label.setVisible(bool(warnings))
        body.addWidget(self.warning_label)
        layout.addWidget(self.details)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName("Approved work status")
        self.status_label.hide()

        row = QHBoxLayout()
        row.addWidget(self.status_label, 1)
        self.reason_edit = QLineEdit()
        self.reason_edit.setPlaceholderText("Why not? (optional, sent to the assistant)")
        self.reason_edit.setAccessibleName("Reason for declining")
        self.reason_edit.returnPressed.connect(self._confirm_decline)
        self.reason_edit.hide()
        row.addWidget(self.reason_edit, 1)
        self.spacer = QWidget()
        row.addWidget(self.spacer, 1)
        self.approve_btn = QPushButton("✓ Approve")
        self.approve_btn.setAccessibleName("Approve the proposed work")
        self.approve_btn.clicked.connect(self._on_approve)
        row.addWidget(self.approve_btn)
        self.decline_btn = QPushButton("✗ Decline")
        self.decline_btn.setAccessibleName("Decline the proposed work")
        self.decline_btn.clicked.connect(self._on_decline)
        row.addWidget(self.decline_btn)
        self.revoke_btn = QPushButton("Revoke")
        self.revoke_btn.setAccessibleName("Revoke the approved work")
        self.revoke_btn.setToolTip("End this approval now; later hardware calls ask again")
        self.revoke_btn.clicked.connect(lambda: self.revoke_requested.emit(self.request_id))
        self.revoke_btn.hide()
        row.addWidget(self.revoke_btn)
        layout.addLayout(row)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def _table(self, name: str, headers: list[str], rows: list[list[str]]) -> QTableWidget:
        table = QTableWidget(len(rows), len(headers))
        table.setAccessibleName(name)
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for r, cells in enumerate(rows):
            for c, text in enumerate(cells):
                table.setItem(r, c, QTableWidgetItem(text))
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        table.resizeRowsToContents()
        height = header.sizeHint().height() + 2 * table.frameWidth() + sum(
            table.rowHeight(r) for r in range(len(rows)))
        table.setFixedHeight(min(height, 220))
        if height > 220:
            table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        return table

    def _style(self, kind: str) -> None:
        dark = self.palette().color(QPalette.ColorRole.Base).lightness() < 128
        colors = {
            "pending": ("rgba(60, 90, 120, 0.35)", "rgba(200, 220, 240, 0.5)",
                        "rgba(100, 150, 200, 0.6)"),
            "active": ("rgba(60, 120, 60, 0.3)", "rgba(200, 255, 200, 0.5)",
                       "rgba(100, 200, 100, 0.6)"),
            "ended": ("rgba(128, 128, 128, 0.15)", "rgba(128, 128, 128, 0.12)",
                      "rgba(128, 128, 128, 0.4)"),
        }[kind]
        self.setStyleSheet(f"""
            WorkProposalWidget {{
                background-color: {colors[0] if dark else colors[1]};
                border: 1px solid {colors[2]};
                border-radius: 6px;
            }}
            QPushButton {{ padding: 2px 8px; border-radius: 4px; }}
            QLabel {{ font-size: {scaled_pt(9)}pt; }}
        """)

    # --- pending --------------------------------------------------------------

    def _on_approve(self) -> None:
        if self.state != "pending":
            return
        self.state = "approved"
        self.approve_btn.hide()
        self.decline_btn.hide()
        self.reason_edit.hide()
        self.status_label.setText("Approved")
        self.status_label.show()
        self.spacer.hide()
        self.approved.emit(self.request_id)

    def _on_decline(self) -> None:
        """First press reveals the reason field; the second sends."""
        if self.state != "pending":
            return
        if self.reason_edit.isHidden():
            self.spacer.hide()
            self.reason_edit.show()
            self.reason_edit.setFocus()
            self.decline_btn.setText("✗ Send decline")
            return
        self._confirm_decline()

    def _confirm_decline(self) -> None:
        if self.state != "pending":
            return
        self.state = "ended"
        self.approve_btn.setEnabled(False)
        self.decline_btn.setEnabled(False)
        self.declined.emit(self.request_id, self.reason_edit.text().strip())

    # --- active / ended -------------------------------------------------------

    def set_details_visible(self, visible: bool) -> None:
        self.details.setVisible(visible)
        self.details_btn.setText("Hide details" if visible else "Details")

    def set_grant(self, grant: Any) -> None:
        """The approval is in force: show usage, the countdown and Revoke."""
        self.grant = grant
        self.state = "active"
        self.approve_btn.hide()
        self.decline_btn.hide()
        self.reason_edit.hide()
        self.spacer.hide()
        self.status_label.show()
        self.revoke_btn.show()
        self.details_btn.show()
        self.set_details_visible(False)
        self._style("active")
        self._timer.start()
        self.refresh()

    def refresh(self) -> None:
        grant = self.grant
        if grant is None:
            return
        if grant.ended is not None:
            self.set_ended()
            return
        if not grant.active():  # out of time; the owner ends it and we hear back
            self._timer.stop()
            self.expired.emit(self.request_id)
            return
        self.status_label.setText(f"Approved work in force: {grant.usage_text()}")

    def set_ended(self, reason: str | None = None) -> None:
        self._timer.stop()
        self.state = "ended"
        self.revoke_btn.hide()
        self.approve_btn.hide()
        self.decline_btn.hide()
        self.reason_edit.hide()
        self.spacer.hide()
        self.details_btn.show()
        self.set_details_visible(False)
        if self.grant is not None:
            text = f"Approved work: {self.grant.usage_text()}"
        else:
            text = f"Not in force: {reason or 'ended'}"
        self.status_label.setText(text)
        self.status_label.show()
        self._style("ended")
