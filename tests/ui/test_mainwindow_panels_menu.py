"""View > Panels survives other code walking the menu bar (GlitchTip LIGHTFALL-N).

``QAction.menu()`` makes the returned menu's Python wrapper a shiboken child of
the action's wrapper. When that action wrapper is a temporary (anything that
walks ``menuBar().actions()``, such as the agent UI surface snapshot), dropping
it invalidates the menu's wrapper. For a QMenu that C++ created
(``addMenu("Panels")``) this leaves ``_panels_menu`` raising "Internal C++
object already deleted" on the next panel (un)registration, although the menu
itself is still alive.
"""

from __future__ import annotations

import pytest
import shiboken6
from PySide6.QtWidgets import QApplication

from lightfall.ui.panels.base import BasePanel, PanelMetadata


class _DevicesPanel(BasePanel):
    panel_metadata = PanelMetadata(
        id="test.panels_menu.devices", name="Menu Test Devices", category="Devices"
    )


class _UserPanel(BasePanel):
    panel_metadata = PanelMetadata(
        id="test.panels_menu.user", name="Menu Test User", category="User"
    )


class _LatePanel(BasePanel):
    panel_metadata = PanelMetadata(
        id="test.panels_menu.late", name="Menu Test Late", category="User"
    )


_PANELS = (_DevicesPanel, _UserPanel, _LatePanel)


@pytest.fixture()
def registry():
    from lightfall.ui.panels.registry import PanelRegistry

    reg = PanelRegistry.get_instance()
    yield reg
    for cls in _PANELS:
        reg.unregister(cls.panel_metadata.id)
    QApplication.processEvents()


@pytest.fixture()
def window(qtbot, registry):
    from lightfall.ui import LFMainWindow

    registry.register(_DevicesPanel, replace=True)
    registry.register(_UserPanel, replace=True)
    win = LFMainWindow()
    qtbot.addWidget(win)
    QApplication.processEvents()
    return win


def _walk_menu_bar_with_temporary_wrappers(win) -> None:
    # What lightfall.ui.surface.tree._menu_items does: call action.menu() on
    # action wrappers that are dropped afterwards.
    for top in win.menuBar().actions():
        menu = top.menu()
        if menu is None:
            continue
        for action in menu.actions():
            action.menu()


def _panels_menu_entries(win) -> list[str]:
    return [a.text() for a in win._panels_menu.actions()]


def test_panels_menu_survives_temporary_action_wrappers(window):
    _walk_menu_bar_with_temporary_wrappers(window)

    assert shiboken6.isValid(window._panels_menu)
    window._update_panels_menu()
    assert {"Devices", "User"} <= set(_panels_menu_entries(window))


def test_panel_registered_after_surface_snapshot(qtbot, window, registry):
    from lightfall.ui.surface import tree

    window.show()
    qtbot.waitExposed(window)
    tree.build_root(window)  # the agent's UI snapshot; dropped right away

    # qtbot fails the test if the queued _on_panel_registered slot raises.
    registry.register(_LatePanel, replace=True)
    QApplication.processEvents()

    user = next(a for a in window._panels_menu.actions() if a.text() == "User")
    assert "Menu Test Late" in [a.text() for a in user.menu().actions()]


def test_panel_registered_after_a_window_is_deleted(qtbot, registry):
    # A deleted window's DockingManager must not outlive it: the ServiceRegistry
    # keeps a reference, and an unparented manager stayed subscribed to the
    # PanelRegistry singleton, so the next registration reached its deleted
    # IconStripSidebar ("Internal C++ object already deleted").
    from PySide6.QtCore import QEvent

    from lightfall.ui import LFMainWindow

    old = LFMainWindow()
    QApplication.processEvents()
    old.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    del old

    # qtbot fails the test if the stale _on_panel_registered slot raises.
    registry.register(_LatePanel, replace=True)
    QApplication.processEvents()
