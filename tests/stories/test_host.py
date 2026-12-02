"""StoryHost: the live host's document recorder starts and stops cleanly."""

from PySide6.QtCore import QObject, Signal

from lightfall.stories.host import DocumentRecorder


class _Engine(QObject):
    sigDocumentYield = Signal(str, dict)


def test_recorder_collects_only_between_start_and_stop(qtbot):
    engine, rec = _Engine(), DocumentRecorder()
    engine.sigDocumentYield.emit("start", {"uid": "before"})
    rec.start(engine)
    engine.sigDocumentYield.emit("start", {"uid": "u1"})
    engine.sigDocumentYield.emit("stop", {"run_start": "u1", "exit_status": "success"})
    rec.stop()
    engine.sigDocumentYield.emit("start", {"uid": "after"})
    assert [d["uid"] if n == "start" else d["run_start"] for n, d in rec.documents] == ["u1", "u1"]
    rec.stop()  # a second stop is harmless
