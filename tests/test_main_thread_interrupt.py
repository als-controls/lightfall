"""Tests for breaking blocking calls on the main thread."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time

import pytest

from lightfall.utils import main_thread_interrupt as mti

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="signal-based interrupt is POSIX only"
)


@pytest.fixture
def installed():
    """Install the SIGUSR2 handler for one test, then restore the old one."""
    old = signal.getsignal(signal.SIGUSR2)
    mti._installed = False
    assert mti.install()
    yield
    signal.signal(signal.SIGUSR2, old)
    mti._installed = False
    mti._pending = None
    mti._armed_label = None


def _later(fn, delay=0.2):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()
    return t


def test_breaks_event_wait_without_timeout(installed):
    """The case that froze Lightfall: an ophyd-style wait with no timeout."""
    with mti.armed("test"):
        _later(lambda: mti.interrupt_main_thread("stuck"))
        start = time.monotonic()
        with pytest.raises(mti.AgentInterrupt, match="stuck"):
            threading.Event().wait()
    assert time.monotonic() - start < 5


def test_breaks_sleep_and_busy_loop(installed):
    with mti.armed("test"):
        _later(lambda: mti.interrupt_main_thread("sleep"))
        with pytest.raises(mti.AgentInterrupt):
            time.sleep(30)
        _later(lambda: mti.interrupt_main_thread("loop"))
        with pytest.raises(mti.AgentInterrupt):
            while True:
                pass


def test_not_swallowed_by_except_exception(installed):
    with mti.armed("test"):
        _later(lambda: mti.interrupt_main_thread("x"))
        with pytest.raises(mti.AgentInterrupt):
            try:
                time.sleep(30)
            except Exception:  # noqa: BLE001 - the point of the test
                pytest.fail("AgentInterrupt was caught by except Exception")


def test_only_if_armed_sends_nothing_when_idle(installed):
    result = {}
    t = threading.Thread(target=lambda: result.update(sent=mti.interrupt_main_thread("x")))
    t.start()
    t.join()
    assert result["sent"] is False
    time.sleep(0.2)  # would raise here if a signal had been sent


def test_late_interrupt_is_dropped_after_code_finished(installed):
    """The handler re-checks: a timeout interrupt landing after the agent code
    returned must not hit whatever runs next on the main thread."""
    mti._pending = ("late", True)
    mti._handler(signal.SIGUSR2, None)  # not armed -> no exception
    assert mti._pending is None


def test_external_sigusr2_always_interrupts(installed):
    _later(lambda: os.kill(os.getpid(), signal.SIGUSR2))
    with pytest.raises(mti.AgentInterrupt, match="SIGUSR2"):
        time.sleep(30)


def test_refuses_to_run_on_main_thread(installed):
    with pytest.raises(RuntimeError):
        mti.interrupt_main_thread("x", only_if_armed=False)


def test_main_thread_stack_from_worker():
    out = {}
    t = threading.Thread(target=lambda: out.update(stack=mti.main_thread_stack()))
    t.start()
    t.join()
    assert "test_main_thread_stack_from_worker" in out["stack"]


# --- run_on_main_thread end to end ------------------------------------------


def _call_from_worker(qtbot, fn, **kwargs):
    from lightfall.claude._internal.threading import run_on_main_thread

    out: dict = {}

    def work():
        try:
            out["value"] = run_on_main_thread(fn, **kwargs)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=work, daemon=True)
    t.start()
    qtbot.waitUntil(lambda: not t.is_alive(), timeout=15000)
    return out


def test_run_on_main_thread_interrupts_blocked_code(qtbot, installed):
    def blocks():
        threading.Event().wait()

    out = _call_from_worker(qtbot, blocks, timeout=0.5, interrupt_on_timeout=True, label="blocks")
    assert "AgentInterrupt" in str(out["error"])
    assert "blocks interrupted after" in str(out["error"])
    assert mti.armed_label() is None


def test_run_on_main_thread_returns_result_when_code_handles_interrupt(qtbot, installed):
    def handles():
        try:
            threading.Event().wait()
        except mti.AgentInterrupt as exc:
            return f"stopped: {exc}"

    out = _call_from_worker(qtbot, handles, timeout=0.5, interrupt_on_timeout=True)
    assert out["value"].startswith("stopped:")


def test_run_on_main_thread_never_interrupts_unrelated_work(qtbot, installed):
    """If the main thread is busy with something else, our code never started:
    time out without interrupting the other work."""
    from lightfall.claude._internal.threading import run_on_main_thread

    out: dict = {}

    def work():
        try:
            run_on_main_thread(lambda: None, timeout=0.3, interrupt_on_timeout=True)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=work, daemon=True)
    t.start()
    time.sleep(1.0)  # main thread "busy"; must NOT be interrupted
    t.join(timeout=5)
    assert "never started" in str(out["error"])
    qtbot.wait(50)  # let the queued call run harmlessly


def test_run_on_main_thread_default_does_not_interrupt(qtbot, installed):
    release = threading.Event()

    def slow():
        release.wait(5)
        return "done"

    out: dict = {}
    from lightfall.claude._internal.threading import run_on_main_thread

    def work():
        try:
            out["value"] = run_on_main_thread(slow, timeout=0.3)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc
        finally:
            release.set()

    t = threading.Thread(target=work, daemon=True)
    t.start()
    qtbot.waitUntil(lambda: not t.is_alive(), timeout=10000)
    assert "still running" in str(out["error"])


# --- regressions --------------------------------------------------------------


def test_breaks_ophyd_stage_whose_readback_never_matches(installed):
    """Replays the hang from Dec 2026: Device.stage() applies stage_sigs with
    ``sig.set(val).wait()`` (no timeout); a readback that never equals the
    setpoint blocked the main thread forever."""
    from ophyd import Component as Cpt
    from ophyd import Device, Signal

    class Mismatch(Signal):
        def put(self, value, **kwargs):  # stores an index, not the string
            super().put({"Multiple": 1}.get(value, value), **kwargs)

    class Cam(Device):
        image_mode = Cpt(Mismatch, value=2)

    cam = Cam(name="cam")
    cam.stage_sigs["image_mode"] = "Multiple"
    with mti.armed("stage"):
        _later(lambda: mti.interrupt_main_thread("stage hung"), delay=0.5)
        with pytest.raises(mti.AgentInterrupt):
            cam.stage()


def test_ipython_run_cell_reports_interrupt(installed):
    """run_cell turns the interrupt into error_in_exec, which the tool reports."""
    from IPython.core.interactiveshell import InteractiveShell

    from lightfall.plugins.agents.ipython_tools import _interrupt_details

    shell = InteractiveShell()
    try:
        with mti.armed("cell"):
            _later(lambda: mti.interrupt_main_thread("cell timeout"))
            result = shell.run_cell("import threading\nthreading.Event().wait()")
    finally:
        shell.clear_instance()
    assert isinstance(result.error_in_exec, mti.AgentInterrupt)
    details = _interrupt_details(result.error_in_exec)
    assert "wait" in details["interrupted_at"]
    assert "half-done" in details["note"]
