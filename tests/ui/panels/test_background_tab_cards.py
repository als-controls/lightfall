"""Approval and question cards on a background tab are made visible (review #16).

Only the main tab's approvals raised a toast and flashed the sidebar icon;
a card opened by a secondary tab (or a question on any tab) sat unseen
until it timed out. Nothing here may answer a card: the panel only points
the user at it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lightfall.ui.panels import claude_panel as panel_mod
from lightfall.ui.panels.claude.agent_session_tab import AgentSessionTab
from tests.claude.test_submit_user_prompt import w  # noqa: F401
from tests.ui.panels.test_claude_panel_tabs import _spec, panel  # noqa: F401
from tests.ui.panels.test_voice_queue_handover import build_env  # noqa: F401

Q = [{"question": "Go?", "header": "H", "multiSelect": False,
      "options": [{"label": "Yes", "description": ""}]}]


class _Toasts:
    def __init__(self):
        self.shown: list[tuple[str, str]] = []

    def warning(self, title, text="", duration=None, **kw):
        self.shown.append((title, text))
        return SimpleNamespace(hide=lambda: None)

    info = warning


@pytest.fixture
def toasts(monkeypatch):
    t = _Toasts()
    monkeypatch.setattr(panel_mod.ToastManager, "get_instance", staticmethod(lambda: t))
    return t


# --- widget: reports its open cards ------------------------------------------

def test_widget_reports_question_cards_opening_and_closing(w):  # noqa: F811
    counts, opened = [], []
    w.cards_changed.connect(counts.append)
    w.card_opened.connect(opened.append)
    w.agent.question_requested.emit("q1", Q)
    assert opened == ["question"] and counts[-1] == 1
    w._on_question_cancelled("q1")
    assert counts[-1] == 0


def test_widget_reports_permission_cards(w):  # noqa: F811
    counts, opened = [], []
    w.cards_changed.connect(counts.append)
    w.card_opened.connect(opened.append)
    w.agent.permission_requested.emit("p1", "move_motor", {})
    assert opened == ["approval"] and counts[-1] == 1
    w.agent.permission_expired.emit("p1")
    assert counts[-1] == 0
    assert w.agent.permission_answers == []  # nothing answered it


def test_tab_passes_card_signals_up(qtbot, build_env):  # noqa: F811
    tab = AgentSessionTab()
    qtbot.addWidget(tab)
    counts, opened = [], []
    tab.cards_changed.connect(counts.append)
    tab.card_opened.connect(opened.append)
    tab.initialize()
    tab.claude_widget.agent.question_requested.emit("q1", Q)
    assert opened == ["question"] and counts[-1] == 1
    tab.reload_agent()  # the card goes with the old widget: no stale mark
    assert counts[-1] == 0


# --- panel: badge + toast ----------------------------------------------------

def _label(panel, tab):  # noqa: F811
    return panel._tabs.tabText(panel._tabs.indexOf(tab))


def test_background_tab_with_an_open_card_is_marked(panel, toasts):  # noqa: F811
    panel._open_agent_tab(_spec("saxs"))
    saxs = panel._find_tab("saxs")
    panel._tabs.setCurrentIndex(0)
    saxs.cards_changed.emit(1)
    assert _label(panel, saxs) != "saxs" and _label(panel, saxs).startswith("saxs")
    panel._tabs.setCurrentWidget(saxs)  # the card is on screen now
    assert _label(panel, saxs) == "saxs"
    panel._tabs.setCurrentIndex(0)  # still unanswered: the mark returns
    assert _label(panel, saxs) != "saxs"
    saxs.cards_changed.emit(0)
    assert _label(panel, saxs) == "saxs"


def test_background_tab_card_raises_a_toast(panel, toasts):  # noqa: F811
    panel._open_agent_tab(_spec("saxs"))
    saxs = panel._find_tab("saxs")
    panel._tabs.setCurrentIndex(0)
    saxs.card_opened.emit("approval")
    saxs.card_opened.emit("question")
    assert len(toasts.shown) == 2
    assert all("saxs" in title + text for title, text in toasts.shown)


def test_main_tab_question_in_background_raises_a_toast(panel, toasts):  # noqa: F811
    panel._open_agent_tab(_spec("saxs"))  # saxs is current; lightfall is behind
    panel._lightfall_tab.card_opened.emit("question")
    assert len(toasts.shown) == 1


def test_main_tab_approval_keeps_its_own_toast_only(panel, toasts):  # noqa: F811
    # The main tab's approvals already get the actionable toast from
    # approval_needed; card_opened must not add a second one.
    panel._open_agent_tab(_spec("saxs"))
    panel._lightfall_tab.card_opened.emit("approval")
    assert toasts.shown == []
