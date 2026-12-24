"""
Theme-aware styling utilities for logbook widgets.

Provides colors and stylesheets that adapt to the system's light/dark theme.
"""

from __future__ import annotations

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication


def scaled_pt(ref_pt: float) -> int:
    """Scale a logbook font point size to the Appearance base font size.

    ``ref_pt`` is the design size at the reference 10pt base, so logbook text
    stays proportional to the Appearance > Font Size setting. Read at the time
    a widget/stylesheet is built, so callers pick up changes on the next
    (re)render.

    Args:
        ref_pt: The point size at the reference 10pt base.

    Returns:
        The scaled point size.
    """
    from lightfall.ui.theme import ThemeManager

    return ThemeManager.get_instance().scale_pt(ref_pt)


def is_dark_theme() -> bool:
    """
    Detect if the application is using a dark theme.

    Returns:
        True if the current theme appears to be dark.
    """
    app = QApplication.instance()
    if app is None:
        return False

    palette = app.palette()
    window_color = palette.color(QPalette.ColorRole.Window)
    # Consider it dark if the window background luminance is low
    luminance = (
        0.299 * window_color.redF()
        + 0.587 * window_color.greenF()
        + 0.114 * window_color.blueF()
    )
    return luminance < 0.5


def get_code_background_color() -> str:
    """
    Get the background color for code blocks.

    Returns:
        CSS color string appropriate for the current theme.
    """
    if is_dark_theme():
        return "#2d2d2d"  # Dark gray
    else:
        return "#f5f5f5"  # Light gray
