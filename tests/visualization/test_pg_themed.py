"""Tests for the themed pyqtgraph wrapper (`lightfall.visualization.pg`).

The wrapper is a drop-in replacement for ``import pyqtgraph as pg`` that pulls
default colors from :mod:`lightfall.visualization.theme`. It must:

* Re-export the pyqtgraph namespace.
* Inject palette colors when the caller did not pass an explicit pen/brush.
* Leave explicit pens/brushes alone, even after a retheme.
* Support live retheme via ``retheme_all(colors=...)``.
* Expose a ``series_pen(i)`` helper that cycles through palette line colors.
* Use a weak registry so destroyed items do not leak.
"""

from __future__ import annotations

import gc

import pytest

pytest.importorskip("pyqtgraph")
pytest.importorskip("PySide6")

import pyqtgraph as pg  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402

from lightfall.visualization import pg as themed_pg  # noqa: E402
from lightfall.visualization.theme import (  # noqa: E402
    DARK_VIZ_COLORS,
    LIGHT_VIZ_COLORS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _color_name(value) -> str:
    """Normalize a pen / brush / color spec to a lowercase ``#rrggbb`` string."""
    if hasattr(value, "color"):  # QPen / QBrush
        return value.color().name().lower()
    return QColor(value).name().lower()


@pytest.fixture(autouse=True)
def _isolate_registry(monkeypatch):
    """Each test sees a clean weak registry and a deterministic dark palette.

    ``_current_colors()`` consults the ThemeManager singleton, which other
    tests in the same process may have initialized (with a light theme on CI
    runners); pin it so these tests don't depend on execution order.
    """
    monkeypatch.setattr(themed_pg, "_current_colors", lambda: DARK_VIZ_COLORS)
    themed_pg._themed_items.clear()
    yield
    themed_pg._themed_items.clear()


# ---------------------------------------------------------------------------
# Re-exports
# ---------------------------------------------------------------------------


class TestReexports:
    def test_plotwidget_is_pg(self):
        assert themed_pg.PlotWidget is pg.PlotWidget

    def test_mkpen_is_pg(self):
        assert themed_pg.mkPen is pg.mkPen

    def test_imageview_is_pg(self):
        assert themed_pg.ImageView is pg.ImageView


# ---------------------------------------------------------------------------
# PlotDataItem
# ---------------------------------------------------------------------------


class TestPlotDataItem:
    def test_no_pen_uses_primary_line(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3])
        assert _color_name(item.opts["pen"]) == DARK_VIZ_COLORS.primary_line.lower()

    def test_explicit_pen_is_kept(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3], pen="#ff00ff")
        assert _color_name(item.opts["pen"]) == "#ff00ff"

    def test_retheme_updates_default_pen(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3])
        themed_pg.retheme_all(LIGHT_VIZ_COLORS)
        assert _color_name(item.opts["pen"]) == LIGHT_VIZ_COLORS.primary_line.lower()

    def test_retheme_preserves_explicit_pen(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3], pen="#ff00ff")
        themed_pg.retheme_all(LIGHT_VIZ_COLORS)
        assert _color_name(item.opts["pen"]) == "#ff00ff"


# ---------------------------------------------------------------------------
# ScatterPlotItem
# ---------------------------------------------------------------------------


class TestScatterPlotItem:
    def test_no_brush_uses_primary_line(self, qapp):
        item = themed_pg.ScatterPlotItem(x=[1, 2, 3], y=[1, 2, 3])
        assert _color_name(item.opts["brush"]) == DARK_VIZ_COLORS.primary_line.lower()

    def test_explicit_brush_is_kept(self, qapp):
        item = themed_pg.ScatterPlotItem(x=[1, 2, 3], y=[1, 2, 3], brush="#ff00ff")
        assert _color_name(item.opts["brush"]) == "#ff00ff"

    def test_retheme_updates_default_brush(self, qapp):
        item = themed_pg.ScatterPlotItem(x=[1, 2, 3], y=[1, 2, 3])
        themed_pg.retheme_all(LIGHT_VIZ_COLORS)
        assert _color_name(item.opts["brush"]) == LIGHT_VIZ_COLORS.primary_line.lower()


# ---------------------------------------------------------------------------
# InfiniteLine
# ---------------------------------------------------------------------------


class TestInfiniteLine:
    def test_no_pen_uses_highlight(self, qapp):
        line = themed_pg.InfiniteLine(pos=0)
        assert _color_name(line.pen) == DARK_VIZ_COLORS.highlight.lower()

    def test_explicit_pen_is_kept(self, qapp):
        line = themed_pg.InfiniteLine(pos=0, pen="#ff00ff")
        assert _color_name(line.pen) == "#ff00ff"


# ---------------------------------------------------------------------------
# series_pen helper
# ---------------------------------------------------------------------------


class TestSeriesPen:
    def test_returns_first_color_for_zero(self, qapp):
        assert themed_pg.series_pen(0).lower() == DARK_VIZ_COLORS.line_colors[0].lower()

    def test_cycles_through_all_colors(self, qapp):
        for i, expected in enumerate(DARK_VIZ_COLORS.line_colors):
            assert themed_pg.series_pen(i).lower() == expected.lower()

    def test_wraps_past_end(self, qapp):
        n = len(DARK_VIZ_COLORS.line_colors)
        assert (
            themed_pg.series_pen(n).lower()
            == DARK_VIZ_COLORS.line_colors[0].lower()
        )
        assert (
            themed_pg.series_pen(n + 3).lower()
            == DARK_VIZ_COLORS.line_colors[3].lower()
        )


# ---------------------------------------------------------------------------
# Weak registry semantics
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_item_registered_on_construction(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3])
        assert item in themed_pg._themed_items

    def test_dropped_item_is_collected(self, qapp):
        item = themed_pg.PlotDataItem([1, 2, 3])
        assert len(themed_pg._themed_items) == 1
        del item
        gc.collect()
        assert len(themed_pg._themed_items) == 0

    def test_retheme_skips_collected_items(self, qapp):
        """Calling ``retheme_all`` after items are GC'd must not raise."""
        themed_pg.PlotDataItem([1, 2, 3])  # not bound; collectible
        gc.collect()
        themed_pg.retheme_all(LIGHT_VIZ_COLORS)  # must not raise


# ---------------------------------------------------------------------------
# Live views and axes follow a later setConfigOption via retheme_views()
# ---------------------------------------------------------------------------


@pytest.fixture
def _restore_pg_config():
    bg, fg = pg.getConfigOption("background"), pg.getConfigOption("foreground")
    yield
    pg.setConfigOption("background", bg)
    pg.setConfigOption("foreground", fg)


def _bg(view) -> str:
    return view.backgroundBrush().color().name().lower()


class TestRethemeViews:
    def test_default_background_follows_config(self, qtbot, _restore_pg_config):
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        apply_pyqtgraph_theme(theme_colors=_Theme("#101010", "#e0e0e0"))
        view = pg.PlotWidget()
        qtbot.addWidget(view)
        assert _bg(view) == "#101010"

        apply_pyqtgraph_theme(theme_colors=_Theme("#fafafa", "#202020"), is_dark=False)
        assert _bg(view) == "#101010"  # pyqtgraph alone does not notice
        themed_pg.retheme_all()
        assert _bg(view) == "#fafafa"

    def test_explicit_background_is_kept(self, qtbot, _restore_pg_config):
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        view = pg.PlotWidget(background="#123456")
        qtbot.addWidget(view)
        apply_pyqtgraph_theme(theme_colors=_Theme("#fafafa", "#202020"), is_dark=False)
        themed_pg.retheme_all()
        assert _bg(view) == "#123456"

    def test_default_axis_pen_follows_foreground_but_a_chosen_pen_stays(
        self, qtbot, _restore_pg_config
    ):
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        apply_pyqtgraph_theme(theme_colors=_Theme("#101010", "#e0e0e0"))
        view = pg.PlotWidget()
        qtbot.addWidget(view)
        bottom = view.getPlotItem().getAxis("bottom")
        left = view.getPlotItem().getAxis("left")
        bottom.setLabel("x", units="mm")
        left.setPen("#ff0000")
        assert bottom.pen().color().name() == "#e0e0e0"

        apply_pyqtgraph_theme(theme_colors=_Theme("#fafafa", "#202020"), is_dark=False)
        themed_pg.retheme_all()
        assert bottom.pen().color().name() == "#202020"
        assert bottom.labelStyle["color"] == "#202020"  # label re-rendered too
        assert left.pen().color().name() == "#ff0000"

    def test_tick_text_pen_follows_foreground_but_a_chosen_one_stays(
        self, qtbot, _restore_pg_config
    ):
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        apply_pyqtgraph_theme(theme_colors=_Theme("#101010", "#e0e0e0"))
        view = pg.PlotWidget()
        qtbot.addWidget(view)
        bottom = view.getPlotItem().getAxis("bottom")
        left = view.getPlotItem().getAxis("left")
        left.setTextPen("#00ff00")
        assert bottom.textPen().color().name() == "#e0e0e0"  # baked at construction

        apply_pyqtgraph_theme(theme_colors=_Theme("#fafafa", "#202020"), is_dark=False)
        themed_pg.retheme_all()
        assert bottom.textPen().color().name() == "#202020"
        assert bottom.pen().color().name() == "#202020"
        assert left.textPen().color().name() == "#00ff00"

    def test_legend_and_title_labels_follow_foreground(self, qtbot, _restore_pg_config):
        from lightfall.visualization.theme import apply_pyqtgraph_theme

        apply_pyqtgraph_theme(theme_colors=_Theme("#101010", "#e0e0e0"))
        view = pg.PlotWidget()
        qtbot.addWidget(view)
        plot_item = view.getPlotItem()
        plot_item.setTitle("scan")
        legend = plot_item.addLegend()
        plot_item.plot([0, 1], [0, 1], name="det1")
        plot_item.plot([0, 1], [1, 0], name="det2")
        legend.items[1][1].setText("det2", color="#ff00ff")  # caller chose a color
        assert "color:#e0e0e0" in plot_item.titleLabel.item.toHtml()

        apply_pyqtgraph_theme(theme_colors=_Theme("#fafafa", "#202020"), is_dark=False)
        themed_pg.retheme_all()
        assert "color:#202020" in plot_item.titleLabel.item.toHtml()
        assert "color:#202020" in legend.items[0][1].item.toHtml()
        assert "color:#ff00ff" in legend.items[1][1].item.toHtml()


class _Theme:
    """Just enough of ThemeColors for colors_from_theme()."""

    def __init__(self, background: str, text: str) -> None:
        self.background = background
        self.text = text
        self.border = "#444444"
        self.primary = "#3b82f6"
        self.success = "#22c55e"
        self.warning = "#f59e0b"
        self.error = "#ef4444"
