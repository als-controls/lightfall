"""The + button, attachment chips, drop/paste and @device in the assistant's input."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QLabel

from lightfall.agents import attachments as att
from lightfall.claude.widgets import attachments as attach
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(att, "attachments_dir", lambda: tmp_path)
    return tmp_path


def _device(name, **kw):
    return SimpleNamespace(name=name, description=kw.get("description", ""),
                           category=SimpleNamespace(value=kw.get("category", "motor")),
                           device_class="ophyd.EpicsMotor", prefix="BL:" + name, location="")


@pytest.fixture
def devices(monkeypatch):
    found = [_device("sample_lift", description="vertical stage"), _device("sample_x"),
             _device("DetectorDiodeCurrent", category="detector")]
    monkeypatch.setattr(attach, "catalog_devices", lambda: found)
    return found


def _labels(w):  # noqa: F811
    return " | ".join(lbl.text() for lbl in w.findChildren(QLabel))


def _image():
    image = QImage(40, 30, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    return image


def test_screenshot_becomes_a_chip_and_goes_with_the_message(w, folder):  # noqa: F811
    w._attach_widget(w.target_window, "Window screenshot")
    assert not w._attachments.isHidden()
    (item,) = w._attachments.items()
    assert item.kind == "image" and item.path.startswith(str(folder))

    w.input_field.setPlainText("what is this?")
    w._send_query()

    (sent,) = w.agent.sent
    text, images = att.split_images(sent)
    assert text.startswith("what is this?") and [i.label for i in images] == ["Window screenshot"]
    assert w._attachments.items() == [] and w._attachments.isHidden()
    assert w.input_field.toPlainText() == ""
    shown = _labels(w)
    assert "what is this?" in shown and "Attached: Window screenshot" in shown
    assert "attached-image" not in shown


def test_attachments_alone_can_be_sent(w):  # noqa: F811
    w._attach_pasted_image(_image())
    w._send_query()
    assert len(w.agent.sent) == 1 and att.split_images(w.agent.sent[0])[1]


def test_chip_can_be_removed(w):  # noqa: F811
    w._attach_pasted_image(_image())
    w._attachments.remove(w._attachments.items()[0])
    assert w._attachments.items() == [] and w._attachments.isHidden()
    w._send_query()
    assert w.agent.sent == []


def test_text_file_is_inlined_and_bad_files_are_explained(w, tmp_path):  # noqa: F811
    notes = tmp_path / "notes.txt"
    notes.write_text("beam was unstable at 14:00", encoding="utf-8")
    binary = tmp_path / "data.h5"
    binary.write_bytes(b"\x89HDF\x00\x00")
    w._attach_paths([str(notes), str(binary)])
    assert [a.label for a in w._attachments.items()] == ["notes.txt"]
    assert "not a text file" in w.input_field.placeholderText()
    w.input_field.setPlainText("see notes")
    w._send_query()
    assert "beam was unstable at 14:00" in w.agent.sent[0]


def test_image_file_from_disk_is_copied_into_the_folder(w, tmp_path, folder):  # noqa: F811
    src = tmp_path / "elsewhere"
    src.mkdir()
    picture = src / "photo.png"
    _image().save(str(picture))
    w._attach_paths([str(picture)])
    (item,) = w._attachments.items()
    assert item.kind == "image" and item.label == "photo.png" and item.path != str(picture)
    assert att._usable(item.path)


def test_dropping_files_and_pasting_images_on_the_input(w, tmp_path):  # noqa: F811
    notes = tmp_path / "log.txt"
    notes.write_text("x", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(notes))])
    w.input_field.insertFromMimeData(mime)
    picture = QMimeData()
    picture.setImageData(_image())
    w.input_field.insertFromMimeData(picture)
    assert [a.kind for a in w._attachments.items()] == ["text", "image"]
    plain = QMimeData()
    plain.setText("just text")
    w.input_field.insertFromMimeData(plain)
    assert w.input_field.toPlainText() == "just text"


def test_no_more_than_the_limit(w):  # noqa: F811
    for _ in range(att.MAX_ATTACHMENTS + 2):
        w._attach_pasted_image(_image())
    assert len(w._attachments.items()) == att.MAX_ATTACHMENTS
    assert "at most" in w.input_field.placeholderText()


def test_same_device_is_not_added_twice(w, devices):  # noqa: F811
    for _ in range(2):
        w._add_attachment(lambda: attach.device_attachment(devices[0]))
    assert [a.label for a in w._attachments.items()] == ["sample_lift"]


def test_at_mention_brings_the_device_along(w, devices):  # noqa: F811
    w.input_field.setPlainText("why is @sample_lift slow? mail me at a@sample_x")
    w._send_query()
    sent = w.agent.sent[0]
    assert "Device sample_lift (motor)" in sent and "Prefix: BL:sample_lift" in sent
    assert "Device sample_x" not in sent  # an "@" inside a word is not a mention
    assert "Attached: sample_lift" in _labels(w)


def test_at_completion_inserts_the_name(w, devices, qtbot):  # noqa: F811
    w.show()
    qtbot.waitExposed(w)
    w.input_field.setFocus()
    qtbot.keyClicks(w.input_field, "check @lift")
    completer = w.input_field._completer
    assert completer.popup().isVisible()
    assert completer.currentCompletion() == "sample_lift"
    w.input_field._insert_mention("sample_lift")
    assert w.input_field.toPlainText() == "check @sample_lift "


def test_enter_does_not_send_while_the_completion_list_is_open(w, devices, qtbot):  # noqa: F811
    from PySide6.QtCore import Qt

    w.show()
    qtbot.waitExposed(w)
    w.input_field.setFocus()
    qtbot.keyClicks(w.input_field, "@samp")
    assert w.input_field._completer.popup().isVisible()
    qtbot.keyClick(w.input_field, Qt.Key.Key_Return)
    assert w.agent.sent == []


def test_steering_and_queued_messages_carry_attachments(w):  # noqa: F811
    w.agent.can_steer = lambda: False
    w.submit_user_prompt("first")
    w._attach_pasted_image(_image())
    w.input_field.setPlainText("and this")
    w._send_query()
    (queued,) = [it.text for it in w.voice_queue.items()]
    assert att.split_images(queued)[1] and w._attachments.items() == []
    assert "[attached: Pasted image]" in _labels(w) and "attached-image" not in _labels(w)


def test_add_menu_offers_window_panels_file_and_device(w):  # noqa: F811
    panel = QLabel("plot")
    panel.setWindowTitle("Plot")
    panel.setParent(w.target_window)
    w.target_window.list_open_panels = lambda: ["plot"]
    w.target_window.get_panel = lambda _id: panel
    w.target_window.show()
    panel.show()
    w._build_add_menu()
    titles = [a.text() for a in w._add_menu.actions()]
    assert titles == ["Screenshot of the window", "Screenshot of a panel",
                      "Image or file…", "Device…", "Run…"]
    sub = w._add_submenu
    assert [a.text() for a in sub.actions()] == ["Plot"]
    sub.actions()[0].trigger()
    assert [a.label for a in w._attachments.items()] == ["Plot"]


def test_device_picker_filters_by_name_and_description(devices, qtbot):
    picker = attach.DevicePicker(devices)
    qtbot.addWidget(picker)
    assert picker.list.count() == 3
    picker.filter_edit.setText("vertical")
    assert picker.list.count() == 1 and picker.selected().name == "sample_lift"
    picker.filter_edit.setText("nothing like this")
    assert picker.selected() is None


def test_reset_clears_attachments(w):  # noqa: F811
    w._attach_pasted_image(_image())
    w._on_reset_conversation()
    assert w._attachments.items() == []


# --- runs ---------------------------------------------------------------------------------

_RUN = {"uid": "a1b2c3d4-0000-1111-2222-333344445555", "plan_name": "scan_1d", "scan_id": 42,
        "time": 1797300000.0, "exit_status": "success", "num_points": 21,
        "motors": ["sample_lift"], "detectors": ["DetectorDiodeCurrent"]}


def test_run_attachment_gives_the_assistant_the_uid_and_what_it_was():
    a = attach.run_attachment(_RUN)
    assert a.kind == "run" and a.label == "scan_1d #42 (a1b2c3d4)"
    assert "Run a1b2c3d4-0000-1111-2222-333344445555" in a.text
    assert "Plan: scan_1d (scan_id 42)" in a.text and "21 points" in a.text
    assert "Motors: sample_lift" in a.text and "Detectors: DetectorDiodeCurrent" in a.text
    bare = attach.run_attachment({"uid": "ffffffff-1", "time": None})
    assert bare.label == "unknown (ffffffff)" and "Started: ?" in bare.text


def test_run_picker_fills_when_runs_arrive(qtbot):
    from PySide6.QtWidgets import QDialogButtonBox

    picker = attach.RunPicker()
    qtbot.addWidget(picker)
    ok = picker.buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert "Loading" in picker.status.text() and not ok.isEnabled()
    assert picker.selected() is None
    picker.set_runs([_RUN, {**_RUN, "uid": "bbbbbbbb-2", "scan_id": 41}])
    assert ok.isEnabled() and picker.selected()["scan_id"] == 42
    assert "scan_1d  #42  21 points  success  (a1b2c3d4)" in picker.list.item(0).text()
    picker.set_runs([])
    assert "no runs" in picker.status.text() and not ok.isEnabled()
    picker.set_error("The data catalog is not connected")
    assert picker.status.text() == "The data catalog is not connected"


def test_fetch_recent_runs_reads_the_catalog_and_explains_failures(monkeypatch):
    from lightfall.plugins.agents import engine_tools
    from lightfall.services import tiled_service

    class Run:
        def __init__(self, start, stop):
            self.metadata = {"start": start, "stop": stop}

    service = SimpleNamespace(is_connected=True, client=object())
    monkeypatch.setattr(tiled_service.TiledService, "get_instance",
                        classmethod(lambda cls: service))
    monkeypatch.setattr(engine_tools, "_recent_runs", lambda client, limit: [
        Run({"uid": "u1", "plan_name": "count", "time": 5.0, "detectors": ["d"]},
            {"exit_status": "success", "num_events": {"primary": 3}}),
        Run({"uid": "u2", "plan_name": "scan", "scan_id": 7}, None),
        Run({}, {}),  # no uid: skipped
    ])
    runs = attach.fetch_recent_runs()
    assert [r["uid"] for r in runs] == ["u1", "u2"]
    assert runs[0]["num_points"] == 3 and runs[0]["detectors"] == ["d"]
    assert runs[1]["exit_status"] == "still running" and runs[1]["scan_id"] == 7

    def boom(client, limit):
        raise RuntimeError("timeout")

    monkeypatch.setattr(engine_tools, "_recent_runs", boom)
    with pytest.raises(att.AttachmentError, match="could not be read: timeout"):
        attach.fetch_recent_runs()
    service.is_connected = False
    with pytest.raises(att.AttachmentError, match="not connected"):
        attach.fetch_recent_runs()


def test_picking_a_run_attaches_it_and_it_goes_with_the_message(w, monkeypatch, qtbot):  # noqa: F811
    monkeypatch.setattr(attach, "fetch_recent_runs", lambda: [_RUN])

    def exec_when_loaded(self):
        qtbot.waitUntil(lambda: self.list.count() == 1, timeout=5000)
        return 1

    monkeypatch.setattr(attach.RunPicker, "exec", exec_when_loaded)
    w._attach_run()
    assert [a.label for a in w._attachments.items()] == ["scan_1d #42 (a1b2c3d4)"]
    w.input_field.setPlainText("why does this dip?")
    w._send_query()
    assert "Run a1b2c3d4-0000-1111-2222-333344445555" in w.agent.sent[0]
    assert "Attached: scan_1d #42 (a1b2c3d4)" in _labels(w)


def test_catalog_failure_is_shown_in_the_picker(w, monkeypatch, qtbot):  # noqa: F811
    def fail():
        raise att.AttachmentError("The data catalog is not connected")

    monkeypatch.setattr(attach, "fetch_recent_runs", fail)
    seen = []

    def exec_until_error(self):
        qtbot.waitUntil(lambda: "not connected" in self.status.text(), timeout=5000)
        seen.append(self.status.text())
        return 0

    monkeypatch.setattr(attach.RunPicker, "exec", exec_until_error)
    w._attach_run()
    assert seen == ["The data catalog is not connected"] and w._attachments.items() == []
