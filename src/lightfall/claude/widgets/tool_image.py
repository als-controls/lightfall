"""Images a tool returned (screenshots and the like), shown inline in the chat.

Tool results otherwise never reach the chat, so without this the user cannot
see a screenshot the assistant took to show them. Each image is a thumbnail;
clicking it opens the full-size picture in its own window.
"""
from __future__ import annotations

import base64
import binascii
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QScrollArea, QVBoxLayout, QWidget

#: Largest thumbnail drawn in the chat; the full picture opens on click.
THUMB_W, THUMB_H = 480, 270


def _field(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def tool_result_images(content: Any) -> list[QPixmap]:
    """The pictures among a tool result's content blocks (unreadable ones skipped).

    Content is a string (no images) or a list of blocks; an image block is
    ``{"type": "image", "source": {"type": "base64", "data": ..., "media_type": ...}}``.
    """
    if not isinstance(content, list):
        return []
    images = []
    for item in content:
        if _field(item, "type") != "image":
            continue
        source = _field(item, "source") or {}
        if _field(source, "type") != "base64":
            continue
        try:
            raw = base64.b64decode(_field(source, "data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            continue
        pixmap = QPixmap()
        if raw and pixmap.loadFromData(raw):
            images.append(pixmap)
    return images


class ToolImage(QLabel):
    """A thumbnail of one tool-returned image; click for the full size."""

    def __init__(self, pixmap: QPixmap, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap = pixmap
        thumb = pixmap
        if pixmap.width() > THUMB_W or pixmap.height() > THUMB_H:
            thumb = pixmap.scaled(THUMB_W, THUMB_H, Qt.AspectRatioMode.KeepAspectRatio,
                                  Qt.TransformationMode.SmoothTransformation)
        self.setPixmap(thumb)
        self.setFixedSize(thumb.size())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to view full size")
        self.setAccessibleName("Image from the assistant")
        self.setStyleSheet("QLabel { border: 1px solid palette(mid); }")
        self._viewer: QDialog | None = None

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_viewer()
        super().mouseReleaseEvent(event)

    def open_viewer(self) -> QDialog:
        """Show the full-size picture (non-modal; one window per thumbnail)."""
        if self._viewer is None:
            dlg = QDialog(self.window())
            dlg.setWindowTitle("Image from the assistant")
            label = QLabel()
            label.setPixmap(self._pixmap)
            scroll = QScrollArea()
            scroll.setWidget(label)
            layout = QVBoxLayout(dlg)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(scroll)
            screen = self.screen().availableGeometry() if self.screen() else None
            w, h = self._pixmap.width() + 24, self._pixmap.height() + 24
            if screen is not None:
                w, h = min(w, int(screen.width() * 0.9)), min(h, int(screen.height() * 0.9))
            dlg.resize(w, h)
            self._viewer = dlg
        self._viewer.show()
        self._viewer.raise_()
        self._viewer.activateWindow()
        return self._viewer
