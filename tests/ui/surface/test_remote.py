"""The UI surface over IPC (ui.snapshot / ui.act / ui.wait / ui.screenshot)."""

from __future__ import annotations

import time

import pytest
from loguru import logger

from lightfall.ui.surface import act as surface_act
from lightfall.ui.surface import remote as remote_mod
from lightfall.ui.surface.remote import ACTIONS, PREF_KEY, RemoteSurface
from tests.ui.surface.test_tools import window  # noqa: F401 - fixture


class _Handle:
    def __init__(self, ipc, suffix):
        self.ipc, self.suffix = ipc, suffix

    def unregister(self):
        self.ipc.actions.pop(self.suffix, None)


class _IPC:
    def __init__(self):
        self.actions: dict = {}
        self.replies: list = []

    def register_action(self, suffix, cb, *, description="", main_thread=True, trusted=False,
                        **_k):
        assert trusted and not main_thread
        self.actions[suffix] = cb
        return _Handle(self, suffix)

    def reply(self, subject, data):
        self.replies.append((subject, data))


class _Prefs:
    def __init__(self, value=False):
        self.value, self.slots = value, []

    def get(self, key, default=None):
        return self.value if key == PREF_KEY else default

    def subscribe(self, key, slot):
        self.slots.append(slot)

    def unsubscribe(self, key, slot):
        self.slots.remove(slot)

    def set(self, value):
        self.value = value
        for s in list(self.slots):
            s(value)


@pytest.fixture
def surface(qtbot):
    ipc, prefs = _IPC(), _Prefs(False)
    s = RemoteSurface(ipc, prefs)
    s.start()
    yield s, ipc, prefs
    s.stop()
    surface_act.set_paused(None)


def _call(qtbot, ipc, suffix, data, ident="claude-code"):
    n = len(ipc.replies)
    ipc.actions[suffix](suffix, {**data, "_identity": {"app_name": ident}}, f"r{n}")
    qtbot.waitUntil(lambda: len(ipc.replies) > n, timeout=15000)
    return ipc.replies[n][1]


def test_actions_registered_only_while_on(surface):
    s, ipc, prefs = surface
    assert ipc.actions == {} and not s.enabled
    prefs.set(True)
    assert sorted(ipc.actions) == sorted(ACTIONS)
    prefs.set(False)
    assert ipc.actions == {}


def test_snapshot_and_act_with_identity_logged(surface, window, qtbot):  # noqa: F811
    s, ipc, prefs = surface
    prefs.set(True)
    r = _call(qtbot, ipc, "ui.snapshot", {})
    assert 'field "Title"' in r["text"]
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        r = _call(qtbot, ipc, "ui.act", {"action": "fill", "role": "field", "name": "Title",
                                         "value": "hi"}, ident="claude-code@laptop")
    finally:
        logger.remove(sink)
    assert r["result"]["ok"] is True and window.edit.text() == "hi"
    assert any("remote ui.act by claude-code@laptop" in ln for ln in lines)
    qtbot.waitUntil(lambda: s.banner_visible, timeout=2000)


def test_act_refused_when_paused_or_aborted(surface, window, qtbot):  # noqa: F811
    s, ipc, prefs = surface
    prefs.set(True)
    surface_act.set_paused("a story is paused")
    r = _call(qtbot, ipc, "ui.act", {"action": "click", "role": "button", "name": "Go"})
    assert r["status"] == "error" and r["code"] == "denied" and "Paused" in r["message"]
    surface_act.set_paused(None)
    s.abort()
    r = _call(qtbot, ipc, "ui.act", {"action": "click", "role": "button", "name": "Go"})
    assert r["code"] == "denied" and "Aborted" in r["message"]
    prefs.set(False)
    prefs.set(True)  # toggling the setting clears the Abort
    r = _call(qtbot, ipc, "ui.act", {"action": "click", "role": "button", "name": "Go"})
    assert r.get("status") != "error"


def test_user_input_pauses_acts(surface, window, qtbot, monkeypatch):  # noqa: F811
    s, ipc, prefs = surface
    prefs.set(True)
    s._last_user_input = time.monotonic()
    r = _call(qtbot, ipc, "ui.act", {"action": "click", "role": "button", "name": "Go"})
    assert r["code"] == "denied" and "user is using the window" in r["message"]


def test_banner_shows_and_hides(surface, window, qtbot, monkeypatch):  # noqa: F811
    s, ipc, prefs = surface
    monkeypatch.setattr(remote_mod, "ACTIVE_S", 0.2)
    s._on_activity(True)
    assert s.banner_visible
    assert s._banner.label.text() == remote_mod.BANNER_TEXT
    qtbot.waitUntil(lambda: not s.banner_visible, timeout=2000)
    s._on_activity(True)
    s._banner.abort_button.click()
    assert not s.banner_visible and s.refusal() and "Aborted" in s.refusal()


def test_screenshot_returns_png(surface, window, qtbot):  # noqa: F811
    s, ipc, prefs = surface
    prefs.set(True)
    r = _call(qtbot, ipc, "ui.screenshot", {})
    assert r["format"] == "png" and len(r["png_b64"]) > 100
