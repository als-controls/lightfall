"""ClaudePanel.current_session_changed: plugins follow the visible session tab."""

from __future__ import annotations

from pathlib import Path

import pytest

from lightfall.agents.spec import AgentSpec
from lightfall.ui.panels.claude.agent_session_tab import AgentSessionTab
from lightfall.ui.panels.claude_panel import ClaudePanel


@pytest.fixture
def panel(qtbot, monkeypatch):
    from lightfall.agents.bus import AgentBus

    monkeypatch.setattr(AgentSessionTab, "initialize", lambda self: None)
    monkeypatch.setattr(ClaudePanel, "_subscribe_to_claude_settings", lambda self: None)
    AgentBus.reset_instance()
    p = ClaudePanel()
    qtbot.addWidget(p)
    yield p
    AgentBus.reset_instance()


def test_switching_tabs_emits_current_session_changed(panel, qtbot):
    spec = AgentSpec(name="saxs", description="d", prompt="p", scope="core",
                     source_path=Path("saxs.md"))
    with qtbot.waitSignal(panel.current_session_changed, timeout=1000):
        panel._open_agent_tab(spec)  # opening focuses the new tab
    with qtbot.waitSignal(panel.current_session_changed, timeout=1000):
        panel._tabs.setCurrentIndex(0)


def test_sessions_menu_never_lists_on_the_gui_thread(panel, qtbot):
    """Opening the menu shows the cached list and only schedules the (slow) listing."""
    from PySide6.QtWidgets import QMenu

    from lightfall.agents.backend import SessionInfo
    from lightfall.ui.panels.claude.session_list import SessionListCache

    class Store:
        def list_sessions(self, limit=15):
            return [SessionInfo("s1", "First"), SessionInfo("s2", "Second")]

    jobs = []
    panel._sessions_menu = QMenu()
    panel._session_cache = SessionListCache(
        panel, store_factory=lambda: ("k", Store()),
        runner=lambda fn, ok, err: jobs.append((fn, ok)))
    panel._session_cache.changed.connect(panel._on_session_list_changed)

    panel._populate_sessions_menu()
    texts = [a.text() for a in panel._sessions_menu.actions() if not a.isSeparator()]
    assert texts == ["Loading sessions…", "Browse all sessions…"]
    assert len(jobs) == 1

    fn, ok = jobs.pop()
    ok(fn())
    panel._populate_sessions_menu()
    texts = [a.text() for a in panel._sessions_menu.actions() if not a.isSeparator()]
    assert texts == ["First", "Second", "Browse all sessions…"]
