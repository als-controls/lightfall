"""apply_pyqtgraph_theme() takes plot colors from the active theme when given one."""

from __future__ import annotations

import pytest

pg = pytest.importorskip("pyqtgraph")

from lightfall.visualization.theme import (  # noqa: E402
    DARK_VIZ_COLORS,
    LIGHT_VIZ_COLORS,
    applied_foregrounds,
    apply_pyqtgraph_theme,
    colors_from_theme,
)
from lightfall_utils.theming.manager import LIGHT_COLORS, SLATE_COLORS  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_pg_config():
    bg, fg = pg.getConfigOption("background"), pg.getConfigOption("foreground")
    yield
    pg.setConfigOption("background", bg)
    pg.setConfigOption("foreground", fg)


def _cfg(name: str) -> str:
    return pg.mkColor(pg.getConfigOption(name)).name().lower()


def test_theme_colors_drive_background_and_foreground():
    from lightfall_utils.theming.builtin import IslandsThemePlugin
    from lightfall_utils.theming.manager import ThemeColors

    islands = ThemeColors.from_definition(IslandsThemePlugin().get_theme_definition())
    apply_pyqtgraph_theme(is_dark=True, theme_colors=islands)
    assert _cfg("background") == islands.background.lower() == "#18181b"
    assert _cfg("foreground") == islands.text.lower()
    assert islands.text.lower() in applied_foregrounds()


def test_without_theme_colors_the_builtin_palettes_still_apply():
    apply_pyqtgraph_theme(is_dark=True)
    assert _cfg("background") == DARK_VIZ_COLORS.background
    apply_pyqtgraph_theme(is_dark=False)
    assert _cfg("background") == LIGHT_VIZ_COLORS.background


def test_slate_plots_look_as_before():
    """Slate's background equals the old hard-coded dark plot background."""
    assert colors_from_theme(SLATE_COLORS, True).background.lower() == DARK_VIZ_COLORS.background


def test_light_theme_plots_are_light():
    colors = colors_from_theme(LIGHT_COLORS, False)
    assert pg.mkColor(colors.background).lightness() > 200
    assert pg.mkColor(colors.foreground).lightness() < 80
