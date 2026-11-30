"""Widgets inside item-view cells: pyqtgraph ParameterTree, as the Plans form uses.

Trial 2026-11-30: the surface listed the parameter rows but not their values, editors
or picker buttons (they live in setItemWidget cells), so an agent could not set a scan.
"""

import pytest
from pyqtgraph.parametertree import Parameter, ParameterTree
from PySide6.QtWidgets import QMainWindow

import lightfall.ui.widgets.device_selector  # noqa: F401 - registers the "device" type
from lightfall.ui.surface.locate import locate
from lightfall.ui.surface.snapshot import snapshot
from tests.ui.surface.test_act import in_worker


@pytest.fixture
def form(qtbot):
    w = QMainWindow()
    w.setWindowTitle("Lightfall")
    qtbot.addWidget(w)
    root = Parameter.create(name="params", type="group", children=[
        {"name": "motor", "type": "device", "value": "", "categories": ["motor"]},
        {"name": "start", "type": "float", "value": 0.0},
        {"name": "num", "type": "int", "value": 21},
    ])
    tree = ParameterTree(showHeader=False)
    tree.setAccessibleName("Plan parameters")
    tree.setParameters(root, showTop=False)
    w.setCentralWidget(tree)
    w.resize(700, 400)
    w.show()
    qtbot.waitExposed(w)
    w.root = root
    return w


def _line(text, needle):
    return next(ln for ln in text.splitlines() if needle in ln)


def test_rows_show_their_values(form):
    text = snapshot()
    assert '= "0' in _line(text, 'item "start"')
    assert '= "21"' in _line(text, 'item "num"')


def test_device_picker_button_is_named(form):
    text = snapshot()
    assert 'button "Choose motor"' in text


def test_fill_on_a_row_goes_to_its_editor(form, qtbot):
    from lightfall.ui.surface.act import act

    r = in_worker(qtbot, lambda: act("fill", {"role": "item", "name": "start"}, "1000"))
    assert r["ok"], r
    assert form.root.child("start").value() == pytest.approx(1000.0)
    in_worker(qtbot, lambda: act("fill", {"role": "item", "name": "num"}, "11"))
    assert form.root.child("num").value() == 11


def test_open_editor_is_listed_as_a_field_named_after_the_row(form, qtbot):
    from lightfall.ui.surface.act import act

    in_worker(qtbot, lambda: act("click", {"role": "item", "name": "num"}))
    text = snapshot()
    assert 'field "num"' in text
    assert locate({"role": "field", "name": "num"}).widget.isVisible()
