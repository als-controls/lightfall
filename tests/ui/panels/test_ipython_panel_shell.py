"""Tests for IPythonPanel public kernel accessor."""
from __future__ import annotations

import pytest

pytest.importorskip("qtconsole")
pytest.importorskip("ipykernel")

from lightfall.ui.panels.ipython_panel import IPythonPanel


def test_ensure_kernel_then_shell_available(qapp):
    panel = IPythonPanel()
    assert panel.ensure_kernel() is True
    shell = panel.shell
    assert shell is not None
    # The shell is a usable IPython InteractiveShell: it has a user namespace.
    assert hasattr(shell, "user_ns")


# --- agent cells must not disturb the console's input line ---------------------------------

def _pump(qapp, n=200):
    for _ in range(n):
        qapp.processEvents()


@pytest.fixture
def console(qapp):
    panel = IPythonPanel()
    assert panel.ensure_kernel()
    panel.show()
    _pump(qapp)
    yield panel, panel._jupyter_widget
    panel.close()


def test_agent_cells_leave_the_users_input_alone(qapp, console):
    panel, w = console
    w.input_buffer = "partial user typ"
    for code in ["1+1", "undefined_name", "{'a': list(range(30))}", "print('a\\nb\\nc')"]:
        panel.run_agent_cell(code)
        _pump(qapp)
    assert w.input_buffer == "partial user typ"
    text = w._control.document().toPlainText()
    before_prompt = text[: text.rindex("partial user typ")]
    assert "[agent] In" in before_prompt and "NameError: name 'undefined_name'" in before_prompt
    assert "Traceback" not in text  # the kernel's own (multi-line) output is dropped


def test_console_still_runs_user_input_after_agent_errors(qapp, console):
    panel, w = console
    panel.run_agent_cell("1/0")
    _pump(qapp)
    w.input_buffer = "zz = 41 + 1"
    w.execute()
    _pump(qapp)
    assert panel.shell.user_ns["zz"] == 42
    assert w.input_buffer == ""


def test_run_agent_cell_returns_result_and_captured_output(qapp, console):
    panel, _ = console
    result, out, err = panel.run_agent_cell("print('hi'); 6*7")
    assert result.success and result.result == 42 and out == "hi\n" and err == ""
    result, _, _ = panel.run_agent_cell("raise ValueError('boom')")
    assert not result.success and isinstance(result.error_in_exec, ValueError)


def test_user_cells_keep_their_normal_output(qapp, console):
    panel, w = console
    panel.run_agent_cell("1")  # the kernel's parent is restored afterwards
    w.input_buffer = "'user-' + 'out'"
    w.execute()
    _pump(qapp)
    assert "Out[" in w._control.document().toPlainText()
    assert "'user-out'" in w._control.document().toPlainText()
