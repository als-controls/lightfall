"""Panel plugin that provides the Stories panel."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lightfall.plugins.panel_plugin import PanelPlugin

if TYPE_CHECKING:
    from lightfall.ui.panels.base import BasePanel


class StoriesPanelPlugin(PanelPlugin):
    @property
    def name(self) -> str:
        return "stories"

    def get_panel_class(self) -> type[BasePanel]:
        from lightfall.ui.panels.stories.panel import StoriesPanel

        return StoriesPanel
