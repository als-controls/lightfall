"""Session list cache + browser dialog: nothing lists sessions on the GUI thread."""
from __future__ import annotations

from lightfall.agents.backend import SessionInfo, TranscriptEntry
from lightfall.ui.panels.claude.session_list import (
    SessionBrowserDialog,
    SessionListCache,
    format_when,
    matches,
)

A = SessionInfo("a", "Align the mirror", last_modified=1_800_000_000.0, preview="tune pitch")
B = SessionInfo("b", "Sample lift position", preview="where is sample_lift")


class Store:
    def __init__(self, infos):
        self.infos = infos
        self.list_calls = 0

    def list_sessions(self, limit=15):
        self.list_calls += 1
        return list(self.infos)

    def load_transcript(self, session_id):
        return [TranscriptEntry("user", f"hello {session_id}", []),
                TranscriptEntry("assistant", "hi", ["tool"])]


class Deferred:
    """A runner that holds each job until the test releases it."""

    def __init__(self):
        self.jobs = []

    def __call__(self, fn, ok, err):
        self.jobs.append((fn, ok, err))

    def run(self):
        jobs, self.jobs = self.jobs, []
        for fn, ok, err in jobs:
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001
                err(exc)
            else:
                ok(result)


def inline(fn, ok, err):
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001
        err(exc)
    else:
        ok(result)


def test_matches_and_format_when():
    assert matches(A, "") and matches(A, "MIRROR pitch")
    assert not matches(A, "mirror lift")
    assert format_when(B) == ""
    assert format_when(A).startswith("20")


def test_refresh_loads_in_background_and_keeps_result(qtbot):
    store, runner = Store([A, B]), Deferred()
    cache = SessionListCache(store_factory=lambda: ("k", store), runner=runner)
    cache.refresh()
    assert cache.sessions() == [] and not cache.loaded and cache.loading
    with qtbot.waitSignal(cache.changed, timeout=1000):
        runner.run()
    assert cache.sessions() == [A, B] and cache.loaded and not cache.loading


def test_refresh_while_loading_runs_once_more(qtbot):
    store, runner = Store([A]), Deferred()
    cache = SessionListCache(store_factory=lambda: ("k", store), runner=runner)
    cache.refresh()
    cache.refresh()
    cache.refresh()
    assert len(runner.jobs) == 1
    runner.run()
    assert len(runner.jobs) == 1  # the one follow-up
    runner.run()
    assert store.list_calls == 2 and not runner.jobs


def test_failure_keeps_last_list_and_marks_loaded(qtbot):
    store = Store([A])
    cache = SessionListCache(store_factory=lambda: ("k", store), runner=inline)
    cache.refresh()

    def boom(limit=15):
        raise RuntimeError("x")

    store.list_sessions = boom
    cache.refresh()
    assert cache.sessions() == [A] and cache.loaded


def test_backend_change_drops_the_old_list(qtbot):
    stores = {"k1": Store([A]), "k2": Store([B])}
    key = ["k1"]
    runner = Deferred()
    cache = SessionListCache(store_factory=lambda: (key[0], stores[key[0]]), runner=runner)
    cache.refresh()
    runner.run()
    assert cache.sessions() == [A]
    key[0] = "k2"
    cache.refresh()
    assert cache.sessions() == [] and not cache.loaded
    runner.run()
    assert cache.sessions() == [B]


def test_dialog_filters_previews_and_resumes(qtbot):
    store = Store([A, B])
    factory = lambda: ("k", store)  # noqa: E731
    cache = SessionListCache(store_factory=factory, runner=inline)
    dialog = SessionBrowserDialog(cache, store_factory=factory, runner=inline)
    qtbot.addWidget(dialog)
    assert dialog.list.count() == 2 and not dialog.resume_button.isEnabled()

    dialog.search.setText("lift")
    assert dialog.list.count() == 1
    dialog.list.setCurrentRow(0)
    assert "hello b" in dialog.preview.toPlainText()
    assert dialog.resume_button.isEnabled()

    dialog.resume_button.click()
    assert dialog.selected_session_id == "b"
    assert dialog.result() == SessionBrowserDialog.DialogCode.Accepted


def test_dialog_ignores_a_transcript_for_an_old_selection(qtbot):
    store = Store([A, B])
    factory = lambda: ("k", store)  # noqa: E731
    cache = SessionListCache(store_factory=factory, runner=inline)
    runner = Deferred()
    dialog = SessionBrowserDialog(cache, store_factory=factory, runner=runner)
    qtbot.addWidget(dialog)
    dialog.list.setCurrentRow(0)
    dialog.list.setCurrentRow(1)
    runner.run()
    assert "hello b" in dialog.preview.toPlainText()
