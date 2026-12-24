"""Resolve the Islands-layout setting handed to ``ThemeManager.set_islands_mode()``.

The layout is a user preference layered over any theme. When the user has
never chosen (the preference is unset), the theme decides: Islands-styled
themes declare ``ThemeDefinition.islands_layout = True`` and get the layout
by default; flat themes stay flat. A saved choice always wins.
"""

from __future__ import annotations

from typing import Any

from lightfall.ui.theme.manager import ThemeManager
from lightfall.ui.theme.registry import ThemeRegistry

#: lightfall-utils >= 0.4 accepts ``set_islands_mode(None)`` ("follow the theme"),
#: keeps the preference apart from the resolved layout and re-resolves on every
#: theme switch. Older releases take a bool only, so the default is worked out here.
UTILS_RESOLVES_THEME_LAYOUT = hasattr(ThemeManager, "islands_preference")


def theme_prefers_islands(theme_name: str) -> bool:
    """Whether the named (effective, never "system") theme is designed for Islands."""
    plugin = ThemeRegistry.get_instance().get(theme_name)
    if plugin is None:
        return False
    return bool(getattr(plugin.get_theme_definition(), "islands_layout", False))


def islands_setting(saved: Any, theme_mgr: ThemeManager) -> bool | None:
    """The value to pass to ``set_islands_mode``: the saved choice, else the theme default.

    ``saved`` is the preference as stored (None when the user never chose).
    Call after the theme has been applied: with lightfall-utils 0.3.x the
    theme default is resolved here against the manager's effective theme, once,
    so a later theme switch does not re-resolve it until the next call.
    """
    if saved is not None:
        return bool(saved)
    if UTILS_RESOLVES_THEME_LAYOUT:
        return None
    return theme_prefers_islands(theme_mgr.effective_theme_name)
