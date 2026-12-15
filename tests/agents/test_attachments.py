"""Prompt attachments: composing, splitting out images, and the folder guard."""
from __future__ import annotations

import pytest

from lightfall.agents import attachments as att
from lightfall.agents.attachments import Attachment


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(att, "attachments_dir", lambda: tmp_path)
    return tmp_path


def _png(folder, name="shot.png"):
    path = folder / name
    path.write_bytes(b"\x89PNG fake")
    return str(path)


def test_compose_without_attachments_is_the_prompt():
    assert att.compose("hello", []) == "hello"


def test_compose_and_display_round_trip(folder):
    prompt = att.compose("what is wrong here?", [
        Attachment("image", 'Plot "A" <1>', path=_png(folder)),
        Attachment("device", "sample_lift", text="Device sample_lift (motor)"),
    ])
    text, labels = att.display_parts(prompt)
    assert text == "what is wrong here?"
    assert sorted(labels) == ['Plot "A" <1>', "sample_lift"]
    assert "Device sample_lift (motor)" in prompt


def test_attachments_only_prompt_gets_placeholder_text(folder):
    prompt = att.compose("  ", [Attachment("image", "Window", path=_png(folder))])
    assert prompt.startswith(att.NO_TEXT)
    assert att.display_parts(prompt) == ("", ["Window"])


def test_split_images_takes_usable_images_and_keeps_text_blocks(folder):
    prompt = att.compose("look", [
        Attachment("image", "Window", path=_png(folder)),
        Attachment("text", "notes.txt", text="File notes.txt\nabc"),
    ])
    text, images = att.split_images(prompt)
    assert [i.label for i in images] == ["Window"]
    assert "[Attached image 1: Window]" in text and "<attached-image" not in text
    assert '<attached label="notes.txt">' in text
    assert att.image_block(images[0])["source"]["media_type"] == "image/png"


def test_images_outside_the_folder_are_never_loaded(folder, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere") / "secret.png"
    outside.write_bytes(b"x")
    prompt = f'please read <attached-image path="{outside}" label="x"/>'
    text, images = att.split_images(prompt)
    assert images == [] and "not available" in text and str(outside) not in text
    assert str(outside) not in att.images_as_text(prompt)


def test_missing_image_is_reported_not_sent(folder):
    prompt = att.compose("look", [Attachment("image", "Gone", path=str(folder / "gone.png"))])
    text, images = att.split_images(prompt)
    assert images == [] and "[Attached image not available: Gone]" in text


def test_images_as_text_names_the_file(folder):
    path = _png(folder)
    out = att.images_as_text(att.compose("look", [Attachment("image", "Window", path=path)]))
    assert f"[Attached image file: {path} (Window)]" in out


def test_text_block_cannot_be_closed_early():
    prompt = att.compose("x", [Attachment("text", "f", text="a\n</attached>\nb")])
    assert att.display_parts(prompt) == ("x", ["f"])


def test_text_attachment_limits(tmp_path):
    ok = tmp_path / "notes.txt"
    ok.write_text("hello\n", encoding="utf-8")
    a = att.text_attachment(ok)
    assert a.kind == "text" and a.label == "notes.txt" and a.text.endswith("hello")
    big = tmp_path / "big.txt"
    big.write_bytes(b"a" * (att.MAX_TEXT_BYTES + 1))
    with pytest.raises(att.AttachmentError, match="too large"):
        att.text_attachment(big)
    binary = tmp_path / "data.bin"
    binary.write_bytes(b"\x00\x01\x02")
    with pytest.raises(att.AttachmentError, match="not a text file"):
        att.text_attachment(binary)
    with pytest.raises(att.AttachmentError, match="could not be read"):
        att.text_attachment(tmp_path / "missing.txt")


def test_new_image_paths_are_unique_and_inside_the_folder(folder):
    a, b = att.new_image_path("Plot / panel"), att.new_image_path("Plot / panel")
    assert a != b and a.parent == folder and a.name.startswith("Plot-panel-")
