"""Images a tool returns (screenshots) are shown in the chat."""
from __future__ import annotations

import base64

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QColor, QImage

from lightfall.claude.widgets.tool_image import THUMB_W, ToolImage, tool_result_images
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture


def _png_b64(width=40, height=20) -> str:
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor("red"))
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return base64.b64encode(bytes(data)).decode()


def _block(b64):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}}


def test_images_are_picked_out_of_the_content(qapp):
    content = [_block(_png_b64()), {"type": "text", "text": "[Image: source: x.png]"}]
    (pixmap,) = tool_result_images(content)
    assert (pixmap.width(), pixmap.height()) == (40, 20)


def test_text_and_junk_give_no_images(qapp):
    assert tool_result_images("just text") == []
    assert tool_result_images(None) == []
    assert tool_result_images([_block("not base64!"), _block(""), {"type": "text"}]) == []


def test_big_images_get_a_thumbnail_and_open_full_size(qtbot):
    (pixmap,) = tool_result_images([_block(_png_b64(2000, 1000))])
    thumb = ToolImage(pixmap)
    qtbot.addWidget(thumb)
    assert thumb.width() == THUMB_W and thumb.height() == THUMB_W // 2
    viewer = thumb.open_viewer()
    qtbot.addWidget(viewer)
    assert viewer.isVisible()


def test_widget_shows_tool_images_even_with_verbose_off(w):  # noqa: F811
    w.set_verbose_visible(False)
    w._on_tool_result("t1", {"content": [_block(_png_b64())], "is_error": False})
    w._on_tool_result("t2", {"content": "no picture here", "is_error": False})
    images = w.findChildren(ToolImage)
    assert len(images) == 1 and not images[0].isHidden()


def test_tool_result_signal_is_wired(w):  # noqa: F811
    w.agent.tool_result.emit("t1", {"content": [_block(_png_b64())]})
    assert len(w.findChildren(ToolImage)) == 1
