"""Theme integration utilities for visualization widgets.

Provides consistent theming across all visualization types with
PyQtGraph-specific color handling.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from lightfall.ui.theme.manager import ThemeColors


@dataclass
class VisualizationColors:
    """Color palette for visualization widgets.

    Provides named colors optimized for data visualization with
    good contrast and accessibility.

    Attributes:
        background: Plot background color.
        foreground: Text and axis color.
        grid: Grid line color.
        border: Border color.
        primary_line: Primary data line color.
        secondary_line: Secondary data line color.
        highlight: Selection/highlight color.
        fit_line: Curve fit overlay color.
        error_band: Error band fill color.
        colormap: Default colormap name for images.
    """

    background: str = "#1e1e1e"
    foreground: str = "#d4d4d4"
    grid: str = "#3e3e3e"
    border: str = "#4e4e4e"
    primary_line: str = "#3b82f6"  # Blue
    secondary_line: str = "#22c55e"  # Green
    highlight: str = "#f59e0b"  # Amber
    fit_line: str = "#ef4444"  # Red (dashed)
    error_band: str = "#3b82f680"  # Blue with alpha
    colormap: str = "viridis"

    # Additional line colors for multiple traces
    line_colors: tuple[str, ...] = (
        "#3b82f6",  # Blue
        "#22c55e",  # Green
        "#f59e0b",  # Amber
        "#ef4444",  # Red
        "#8b5cf6",  # Purple
        "#06b6d4",  # Cyan
        "#ec4899",  # Pink
        "#84cc16",  # Lime
    )


# Pre-defined color schemes
DARK_VIZ_COLORS = VisualizationColors(
    background="#1e1e1e",
    foreground="#d4d4d4",
    grid="#3e3e3e",
    border="#4e4e4e",
    primary_line="#3b82f6",
    secondary_line="#22c55e",
    highlight="#f59e0b",
    fit_line="#ef4444",
    error_band="#3b82f680",
    colormap="viridis",
)

LIGHT_VIZ_COLORS = VisualizationColors(
    background="#ffffff",
    foreground="#1f2937",
    grid="#e5e7eb",
    border="#d1d5db",
    primary_line="#2563eb",
    secondary_line="#16a34a",
    highlight="#d97706",
    fit_line="#dc2626",
    error_band="#2563eb40",
    colormap="viridis",
)


def get_visualization_colors(is_dark: bool = True) -> VisualizationColors:
    """Get visualization color palette based on theme.

    Args:
        is_dark: Whether dark theme is active.

    Returns:
        VisualizationColors for the theme.
    """
    return DARK_VIZ_COLORS if is_dark else LIGHT_VIZ_COLORS


def colors_from_theme(theme_colors: ThemeColors, is_dark: bool) -> VisualizationColors:
    """Create visualization colors from ThemeColors.

    Maps application theme colors to visualization-specific colors,
    ensuring good contrast for data display.

    Args:
        theme_colors: ThemeColors from ThemeManager.
        is_dark: Whether the theme is dark.

    Returns:
        VisualizationColors derived from theme.
    """
    return VisualizationColors(
        background=theme_colors.background,
        foreground=theme_colors.text,
        grid=theme_colors.border,
        border=theme_colors.border,
        primary_line=theme_colors.primary,
        secondary_line=theme_colors.success,
        highlight=theme_colors.warning,
        fit_line=theme_colors.error,
        error_band=f"{theme_colors.primary}80",  # Add alpha
        colormap="viridis" if is_dark else "plasma",
    )


def apply_pyqtgraph_theme(
    is_dark: bool = True, theme_colors: ThemeColors | None = None
) -> None:
    """Apply theme to PyQtGraph global settings.

    Called at application startup and again on every theme change (the main
    window's ``_apply_theme``). Only widgets created afterwards pick these
    globals up; :func:`lightfall.visualization.pg.retheme_all` refreshes the
    live ones.

    Args:
        is_dark: Whether dark theme is active.
        theme_colors: The active theme's colors. When given, plot background,
            axes and grid follow the theme (via :func:`colors_from_theme`);
            otherwise the built-in dark/light defaults are used.
    """
    try:
        import pyqtgraph as pg

        if theme_colors is not None:
            colors = colors_from_theme(theme_colors, is_dark)
        else:
            colors = get_visualization_colors(is_dark)

        # Remember every foreground that live axes may have been built with,
        # so retheme_views() can tell a defaulted axis pen from a chosen one.
        _remember_foreground(pg.getConfigOption("foreground"))
        _remember_foreground(colors.foreground)

        # Set default background
        pg.setConfigOption("background", colors.background)
        pg.setConfigOption("foreground", colors.foreground)

        # Enable antialiasing for smoother plots
        pg.setConfigOption("antialias", True)

        # Image arrays are indexed (row, col) = (y, x) everywhere in Lightfall
        # (numpy / Tiled / area-detector convention). Tell pyqtgraph to match so
        # ImageItems map array axis-0 -> y and axis-1 -> x instead of pyqtgraph's
        # legacy col-major default (which transposes the display). This is the
        # single global source of truth; individual image widgets no longer set
        # axisOrder or pre-transpose their frames. Must be set before any
        # ImageItem is constructed — this runs at startup (main window) before
        # any image panel loads.
        pg.setConfigOption("imageAxisOrder", "row-major")

        logger.debug(
            "Applied PyQtGraph theme (dark={}, background={})", is_dark, colors.background
        )
    except ImportError:
        logger.warning("PyQtGraph not available for theming")


#: Normalized ``#rrggbb`` names of every pyqtgraph foreground ever applied in
#: this process (including pyqtgraph's own default). An axis whose pen is one
#: of these was never given a pen by its caller.
_APPLIED_FOREGROUNDS: set[str] = set()


def _remember_foreground(color: Any) -> None:
    try:
        from pyqtgraph import mkColor

        _APPLIED_FOREGROUNDS.add(mkColor(color).name().lower())
    except Exception:  # noqa: BLE001 - unusual color spec; nothing to remember
        pass


def applied_foregrounds() -> frozenset[str]:
    """Foreground colors applied so far, as lowercase ``#rrggbb`` strings."""
    return frozenset(_APPLIED_FOREGROUNDS)


def get_colormap(name: str = "viridis") -> Any:
    """Get a colormap by name for image visualization.

    Args:
        name: Colormap name (e.g., "viridis", "plasma", "inferno").

    Returns:
        PyQtGraph colormap or None if not available.
    """
    try:
        import pyqtgraph as pg

        # PyQtGraph has built-in colormaps
        return pg.colormap.get(name)
    except (ImportError, KeyError):
        return None


def make_colormap_lut(name: str = "viridis", n_colors: int = 256) -> Any:
    """Create a lookup table for a colormap.

    Args:
        name: Colormap name.
        n_colors: Number of colors in the table.

    Returns:
        Numpy array of RGBA values or None.
    """
    try:
        import pyqtgraph as pg

        cmap = pg.colormap.get(name)
        if cmap is None:
            return None

        return cmap.getLookupTable(nPts=n_colors)
    except ImportError:
        return None
