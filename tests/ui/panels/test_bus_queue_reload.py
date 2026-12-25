"""Queued agent messages survive a tab reload (review #10).

The bus endpoint lives on the widget, so a reload used to delete every
message still waiting for Accept/Dismiss, and the tab kept its old
"name (n)" badge because the new widget never reported its count.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent

from lightfall.ui.panels.claude.agent_session_tab import AgentSessionTab
from tests.ui.panels.test_voice_queue_handover import build_env  # noqa: F401


def _flush_deletes():
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


def _tab(qtbot):
    tab = AgentSessionTab()
    qtbot.addWidget(tab)
    counts: list[int] = []
    tab.bus_pending_changed.connect(counts.append)
    tab.initialize()
    return tab, counts


def test_reload_keeps_queued_agent_messages_once_and_in_order(qtbot, build_env):  # noqa: F811
    tab, counts = _tab(qtbot)
    old = tab.claude_widget
    old.bus_endpoint.deliver("saxs", "first")
    old.bus_endpoint.deliver("osprey", "second")
    assert counts[-1] == 2

    tab.reload_agent()
    _flush_deletes()
    new = tab.claude_widget
    assert new is not old
    assert new.bus_endpoint.pending() == [("saxs", "first"), ("osprey", "second")]
    assert new._bus_card_model.pending_count() == 2
    assert counts[-1] == 2

    # A message arriving after the reload queues behind the carried ones.
    new.bus_endpoint.deliver("saxs", "third")
    assert [m for _, m in new.bus_endpoint.pending()] == ["first", "second", "third"]


def test_reload_with_nothing_queued_clears_a_stale_badge(qtbot, build_env):  # noqa: F811
    tab, counts = _tab(qtbot)
    old = tab.claude_widget
    old.bus_endpoint.deliver("saxs", "only")
    old.bus_endpoint.dismiss(0)
    old._bus_card_model.mark_dismissed(old._bus_card_model.entries[0])
    counts.append(1)  # what the panel last saw before the dismiss emission
    tab.reload_agent()
    _flush_deletes()
    assert counts[-1] == 0


def test_closing_the_tab_does_not_carry_messages(qtbot, build_env):  # noqa: F811
    tab, _ = _tab(qtbot)
    tab.claude_widget.bus_endpoint.deliver("saxs", "first")
    tab.close_session()
    _flush_deletes()
    tab.initialize()
    assert tab.claude_widget.bus_endpoint.pending() == []
