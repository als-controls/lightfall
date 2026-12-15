"""Attachments for the assistant's input: the chip row, and makers for each kind."""
from __future__ import annotations

from pathlib import Path

import qtawesome as qta
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lightfall.agents.attachments import (
    IMAGE_SUFFIXES,
    MAX_ATTACHMENTS,
    Attachment,
    AttachmentError,
    new_image_path,
    text_attachment,
)
from lightfall.ui.theme import scaled_pt

# Larger images are downsampled by the model anyway; see claude/tools/screenshot.py.
MAX_IMAGE_DIM = 1568

_ICONS = {"image": "mdi6.image-outline", "text": "mdi6.file-document-outline",
          "device": "mdi6.chip"}


# --- makers --------------------------------------------------------------------------------

def _save(pixmap: QPixmap, label: str) -> Attachment:
    if pixmap.isNull():
        raise AttachmentError(f"{label} could not be read as an image")
    if max(pixmap.width(), pixmap.height()) > MAX_IMAGE_DIM:
        pixmap = pixmap.scaled(MAX_IMAGE_DIM, MAX_IMAGE_DIM,
                               Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
    path = new_image_path(label)
    if not pixmap.save(str(path), "PNG"):
        raise AttachmentError(f"{label} could not be saved for sending")
    return Attachment("image", label, path=str(path))


def widget_attachment(widget: QWidget, label: str) -> Attachment:
    """A picture of *widget* as it looks now. GUI thread."""
    return _save(widget.grab(), label)


def image_attachment(image: QImage, label: str = "Pasted image") -> Attachment:
    return _save(QPixmap.fromImage(image), label)


def path_attachment(path: str) -> Attachment:
    """The file at *path*: an image, or a text file. AttachmentError otherwise."""
    p = Path(path)
    if not p.is_file():
        raise AttachmentError(f"{p.name or path} is not a file")
    if p.suffix.lower() in IMAGE_SUFFIXES:
        return _save(QPixmap(str(p)), p.name)
    return text_attachment(p)


def device_attachment(info) -> Attachment:
    """What the catalog says about a device (no hardware read)."""
    category = getattr(getattr(info, "category", None), "value", "") or ""
    lines = [f"Device {info.name}" + (f" ({category})" if category else "")]
    for title, value in (("Description", getattr(info, "description", "")),
                         ("Class", getattr(info, "device_class", "")),
                         ("Prefix", getattr(info, "prefix", "")),
                         ("Location", getattr(info, "location", ""))):
        if value:
            lines.append(f"{title}: {value}")
    lines.append("Read it with your device tools for its current value.")
    return Attachment("device", info.name, text="\n".join(lines))


def catalog_devices() -> list:
    """Every device in the catalog, by name; empty when there is no catalog."""
    try:
        from lightfall.devices.catalog import DeviceCatalog

        return sorted(DeviceCatalog.get_instance().get_all_devices(),
                      key=lambda d: d.name.lower())
    except Exception:  # noqa: BLE001 - no catalog yet (tests, early startup)
        return []


# --- chips ---------------------------------------------------------------------------------

class AttachmentChips(QWidget):
    """The row of things waiting to go with the next message. Hidden when empty."""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[Attachment] = []
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        self.setAccessibleName("Attachments")
        self.hide()

    def items(self) -> list[Attachment]:
        return list(self._items)

    def add(self, attachment: Attachment) -> bool:
        """False (and nothing added) when it is already there or the row is full."""
        if attachment.kind != "image" and any(
                a.kind == attachment.kind and a.label == attachment.label for a in self._items):
            return False
        if len(self._items) >= MAX_ATTACHMENTS:
            return False
        self._items.append(attachment)
        self._rebuild()
        return True

    def remove(self, attachment: Attachment) -> None:
        if attachment in self._items:
            self._items.remove(attachment)
            self._rebuild()

    def clear(self) -> None:
        if self._items:
            self._items.clear()
            self._rebuild()

    def _rebuild(self) -> None:
        while self._layout.count() > 1:
            item = self._layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for index, attachment in enumerate(self._items):
            self._layout.insertWidget(index, self._chip(attachment))
        self.setVisible(bool(self._items))
        self.changed.emit()

    def _chip(self, attachment: Attachment) -> QFrame:
        chip = QFrame()
        chip.setObjectName("AttachmentChip")
        chip.setStyleSheet(
            "#AttachmentChip { border: 1px solid palette(mid); border-radius: 9px; }"
        )
        row = QHBoxLayout(chip)
        row.setContentsMargins(8, 1, 2, 1)
        row.setSpacing(4)
        icon = QLabel()
        icon.setPixmap(qta.icon(_ICONS.get(attachment.kind, "mdi6.paperclip")).pixmap(14, 14))
        row.addWidget(icon)
        name = QLabel(attachment.label if len(attachment.label) <= 28
                      else attachment.label[:27] + "…")
        name.setStyleSheet(f"font-size: {scaled_pt(8)}pt;")
        name.setToolTip(attachment.label)
        row.addWidget(name)
        if attachment.kind == "image":
            chip.setToolTip(f'<img src="{Path(attachment.path).as_uri()}" width="320">')
        close = QToolButton()
        close.setIcon(qta.icon("mdi6.close"))
        close.setAutoRaise(True)
        close.setFixedSize(18, 18)
        close.setToolTip("Remove")
        close.setAccessibleName(f"Remove {attachment.label}")
        close.clicked.connect(lambda _=False, a=attachment: self.remove(a))
        row.addWidget(close)
        return chip


# --- device picker -------------------------------------------------------------------------

class DevicePicker(QDialog):
    """Pick one device from the catalog by typing part of its name."""

    def __init__(self, devices: list, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a device")
        self._devices = devices
        layout = QVBoxLayout(self)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Type to filter")
        self.filter_edit.setAccessibleName("Filter devices")
        self.filter_edit.textChanged.connect(self._refill)
        layout.addWidget(self.filter_edit)
        self.list = QListWidget()
        self.list.setAccessibleName("Devices")
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())
        layout.addWidget(self.list)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(360, 420)
        self._refill("")

    def _refill(self, text: str) -> None:
        needle = text.strip().lower()
        self.list.clear()
        for device in self._devices:
            described = f"{device.name} {getattr(device, 'description', '')}".lower()
            if needle in described:
                self.list.addItem(device.name)
        if self.list.count():
            self.list.setCurrentRow(0)

    def selected(self):
        """The chosen device, or None."""
        item = self.list.currentItem()
        if item is None:
            return None
        return next((d for d in self._devices if d.name == item.text()), None)
