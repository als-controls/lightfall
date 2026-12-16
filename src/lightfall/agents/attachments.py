"""Things a user attaches to a prompt: images, text files, devices.

Prompts travel through the assistant as plain strings (queue, worker, backends),
so attachments ride inside the string as tagged blocks at its end:

    <attached label="notes.txt">
    ...text...
    </attached>
    <attached-image path="...\\shot-1.png" label="Plot panel"/>

Text blocks are read by the model as they are. Image tags name a PNG in this
process's attachment folder; a backend that can send images turns them into image
content (``split_images``), any other replaces them with the file path
(``images_as_text``). Only files inside the attachment folder are ever loaded, so a
tag arriving in someone else's message cannot make the session read other files.

No Qt here.
"""
from __future__ import annotations

import base64
import os
import re
import tempfile
import time
from dataclasses import dataclass
from html import escape, unescape
from pathlib import Path

MAX_TEXT_BYTES = 200_000
MAX_ATTACHMENTS = 8
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff")
_STALE_SECONDS = 7 * 24 * 3600

_IMAGE_TAG = re.compile(r'<attached-image path="([^"]*)" label="([^"]*)"/>')
_TEXT_BLOCK = re.compile(r'<attached label="([^"]*)">\n.*?\n</attached>', re.DOTALL)
#: Stands in for the typed text when a prompt is attachments only.
NO_TEXT = "(see what is attached)"


@dataclass(frozen=True)
class Attachment:
    kind: str  # "image" | "text" | "device"
    label: str
    path: str = ""  # image: a PNG inside attachments_dir()
    text: str = ""  # text / device: what the model reads


@dataclass(frozen=True)
class ImageRef:
    path: str
    label: str


class AttachmentError(ValueError):
    """Why something could not be attached, in words for the user."""


def attachments_dir() -> Path:
    """This process's attachment folder (created; old processes' leftovers pruned)."""
    root = Path(tempfile.gettempdir()) / "lightfall-attachments"
    mine = root / str(os.getpid())
    if not mine.exists():
        mine.mkdir(parents=True, exist_ok=True)
        _prune(root, keep=mine)
    return mine


def _prune(root: Path, keep: Path) -> None:
    cutoff = time.time() - _STALE_SECONDS
    try:
        for folder in root.iterdir():
            if folder == keep or not folder.is_dir() or folder.stat().st_mtime > cutoff:
                continue
            for item in folder.iterdir():
                item.unlink(missing_ok=True)
            folder.rmdir()
    except OSError:
        pass  # another process is using it, or it is already gone


def new_image_path(stem: str = "image") -> Path:
    """A fresh PNG path in the attachment folder."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:40] or "image"
    return attachments_dir() / f"{safe}-{time.time_ns()}.png"


def text_attachment(path: str | os.PathLike) -> Attachment:
    """The text file at *path* as an attachment; AttachmentError if it will not do."""
    p = Path(path)
    try:
        size = p.stat().st_size
        if size > MAX_TEXT_BYTES:
            raise AttachmentError(
                f"{p.name} is too large to attach ({size // 1000} kB; the limit is "
                f"{MAX_TEXT_BYTES // 1000} kB)")
        data = p.read_bytes()
    except OSError as e:
        raise AttachmentError(f"{p.name} could not be read: {e.strerror or e}") from e
    if b"\x00" in data:
        raise AttachmentError(f"{p.name} is not a text file or an image")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return Attachment("text", p.name, text=f"File {p}\n{text.rstrip()}")


def compose(prompt: str, attachments: list[Attachment]) -> str:
    """*prompt* with *attachments* appended as tagged blocks."""
    if not attachments:
        return prompt
    parts = [prompt.strip() or NO_TEXT, ""]
    for a in attachments:
        label = escape(a.label, quote=True)
        if a.kind == "image":
            parts.append(f'<attached-image path="{escape(a.path, quote=True)}" label="{label}"/>')
        else:
            body = a.text.replace("</attached>", "</ attached>")
            parts.append(f'<attached label="{label}">\n{body}\n</attached>')
    return "\n".join(parts)


def _usable(path: str) -> bool:
    try:
        p = Path(path).resolve()
        return p.is_file() and p.is_relative_to(attachments_dir().resolve())
    except (OSError, ValueError):
        return False


def split_images(prompt: str) -> tuple[str, list[ImageRef]]:
    """(*prompt* without its image tags, the images to send with it).

    A tag whose file is missing or lies outside the attachment folder stays in the
    text as a note that the image is not available.
    """
    images: list[ImageRef] = []

    def take(m: re.Match) -> str:
        path, label = unescape(m.group(1)), unescape(m.group(2))
        if not _usable(path):
            return f"[Attached image not available: {label}]"
        images.append(ImageRef(path, label))
        return f"[Attached image {len(images)}: {label}]"

    return _IMAGE_TAG.sub(take, prompt), images


def images_as_text(prompt: str) -> str:
    """*prompt* with each image tag replaced by its file path, for a backend that
    takes text only and can open the file itself."""

    def swap(m: re.Match) -> str:
        path, label = unescape(m.group(1)), unescape(m.group(2))
        if not _usable(path):
            return f"[Attached image not available: {label}]"
        return f"[Attached image file: {path} ({label})]"

    return _IMAGE_TAG.sub(swap, prompt)


def image_block(ref: ImageRef) -> dict:
    """*ref* as an Anthropic image content block."""
    data = base64.b64encode(Path(ref.path).read_bytes()).decode("ascii")
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": data}}


def display_parts(prompt: str) -> tuple[str, list[str]]:
    """(the text the user typed, labels of what was attached), for showing a prompt."""
    labels: list[str] = []

    def take(m: re.Match) -> str:
        labels.append(unescape(m.group(m.lastindex)))
        return ""

    text = _TEXT_BLOCK.sub(take, prompt)
    text = _IMAGE_TAG.sub(take, text).strip()
    if labels and text == NO_TEXT:
        text = ""
    return text, labels
