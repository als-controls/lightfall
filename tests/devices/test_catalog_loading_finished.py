"""Tests for DeviceCatalog.loading_finished / is_loading().

loading_finished fires when the last in-flight backend load ends (loaded,
failed, or removed while loading) and nothing is left loading. Devices are
registered (device_added emitted) before it fires.

Loads are gated with threading.Event so the tests control exactly when each
backend's worker returns.
"""

from __future__ import annotations

import threading

import pytest

from lightfall.devices.catalog import DeviceCatalog
from lightfall.devices.connection_manager import DeviceConnectionManager
from lightfall.devices.model import DeviceInfo

from .test_catalog_unified_load import FakeUnifiedBackend

_GATE_TIMEOUT = 10.0  # seconds; a stuck gate fails the test instead of hanging


class GatedBackend(FakeUnifiedBackend):
    """load_metadata() blocks until release() (or raises, if fail=True)."""

    def __init__(self, n_devices: int = 2, name: str = "gated", fail: bool = False) -> None:
        super().__init__(n_devices=n_devices, name=name)
        self._gate = threading.Event()
        self._fail = fail
        self.started = threading.Event()
        self.returned = threading.Event()

    def release(self) -> None:
        self._gate.set()

    def load_metadata(self) -> list[DeviceInfo]:
        self.started.set()
        try:
            if not self._gate.wait(_GATE_TIMEOUT):
                raise TimeoutError(f"{self.name}: gate never released")
            if self._fail:
                raise RuntimeError(f"{self.name}: intentional load failure")
            return super().load_metadata()
        finally:
            self.returned.set()


@pytest.fixture(autouse=True)
def _reset_singletons():
    DeviceCatalog.reset_instance()
    DeviceConnectionManager.reset_instance()
    yield
    DeviceConnectionManager.reset_instance()
    DeviceCatalog.reset_instance()


@pytest.fixture
def gated():
    """Factory for GatedBackends; releases every gate on teardown so no worker leaks."""
    made: list[GatedBackend] = []

    def _make(**kw) -> GatedBackend:
        b = GatedBackend(**kw)
        made.append(b)
        return b

    yield _make
    for b in made:
        b.release()
        b.returned.wait(_GATE_TIMEOUT)


def _record(catalog: DeviceCatalog) -> list[tuple]:
    """Record device_added and loading_finished in emission order."""
    events: list[tuple] = []
    catalog.device_added.connect(lambda info: events.append(("added", info.name)))
    catalog.loading_finished.connect(lambda: events.append(("finished",)))
    return events


def _finished_count(events: list[tuple]) -> int:
    return sum(1 for e in events if e[0] == "finished")


def _settle(qtbot, ms: int = 300) -> None:
    """Pump the event loop so any stray queued callback/signal would arrive."""
    qtbot.wait(ms)


def test_not_loading_initially():
    catalog = DeviceCatalog.get_instance()
    assert catalog.is_loading() is False


def test_single_backend_fires_once_after_devices_registered(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    backend = gated(n_devices=3, name="solo")

    catalog.add_and_connect_backend(backend)
    assert catalog.is_loading() is True
    assert _finished_count(events) == 0

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        backend.release()

    assert catalog.is_loading() is False
    # device_added for every device precedes loading_finished
    assert events[-1] == ("finished",)
    assert sorted(e[1] for e in events[:-1]) == [f"solo_dev{i}" for i in range(3)]
    for i in range(3):
        assert catalog.get_device_by_name(f"solo_dev{i}") is not None

    _settle(qtbot)
    assert _finished_count(events) == 1


def test_empty_backend_still_fires(qtbot):
    catalog = DeviceCatalog.get_instance()
    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        catalog.add_and_connect_backend(FakeUnifiedBackend(n_devices=0, name="empty"))
    assert catalog.is_loading() is False


def test_two_backends_fire_only_after_both(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    a = gated(name="a")
    b = gated(name="b")
    catalog.add_backend(a)
    catalog.add_backend(b)
    catalog.connect_backends()
    assert catalog.is_loading() is True

    a.release()
    qtbot.waitUntil(lambda: catalog.get_device_by_name("a_dev0") is not None, timeout=5000)
    _settle(qtbot)
    assert _finished_count(events) == 0, "fired while backend 'b' was still loading"
    assert catalog.is_loading() is True

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        b.release()
    assert catalog.is_loading() is False
    assert catalog.get_device_by_name("b_dev1") is not None
    _settle(qtbot)
    assert _finished_count(events) == 1


def test_late_backend_fires_again(qtbot):
    """A backend added after the first load finished produces a second emission."""
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        catalog.add_and_connect_backend(FakeUnifiedBackend(name="first"))
    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        catalog.add_and_connect_backend(FakeUnifiedBackend(name="late"))
    assert _finished_count(events) == 2
    assert catalog.get_device_by_name("late_dev0") is not None


def test_failing_backend_fires(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    backend = gated(name="bad", fail=True)
    catalog.add_and_connect_backend(backend)

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        backend.release()
    assert catalog.is_loading() is False
    assert [e for e in events if e[0] == "added"] == []
    assert "bad" in catalog.backends  # stays registered so it can be retried


def test_failing_and_good_backend_fire_once_after_both(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    bad = gated(name="bad", fail=True)
    good = gated(name="good")
    catalog.add_backend(bad)
    catalog.add_backend(good)
    catalog.connect_backends()

    bad.release()
    bad.returned.wait(_GATE_TIMEOUT)
    _settle(qtbot)
    assert _finished_count(events) == 0, "fired while 'good' was still loading"

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        good.release()
    assert catalog.get_device_by_name("good_dev0") is not None
    _settle(qtbot)
    assert _finished_count(events) == 1


def test_remove_only_loading_backend_fires_immediately(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    backend = gated(name="doomed")
    catalog.add_and_connect_backend(backend)
    assert catalog.is_loading() is True

    with qtbot.waitSignal(catalog.loading_finished, timeout=1000):
        catalog.remove_backend("doomed")
    assert catalog.is_loading() is False

    # The orphaned worker finishing later must not re-emit or register devices.
    backend.release()
    backend.returned.wait(_GATE_TIMEOUT)
    _settle(qtbot)
    assert _finished_count(events) == 1
    assert catalog.get_device_by_name("doomed_dev0") is None


def test_remove_one_of_two_loading_waits_for_other(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    a = gated(name="a")
    b = gated(name="b")
    catalog.add_backend(a)
    catalog.add_backend(b)
    catalog.connect_backends()

    catalog.remove_backend("a")
    _settle(qtbot, 50)
    assert _finished_count(events) == 0
    assert catalog.is_loading() is True

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        b.release()
    a.release()
    a.returned.wait(_GATE_TIMEOUT)
    _settle(qtbot)
    assert _finished_count(events) == 1
    assert catalog.get_device_by_name("a_dev0") is None


def test_remove_loaded_backend_does_not_fire(qtbot):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        catalog.add_and_connect_backend(FakeUnifiedBackend(name="done"))
    catalog.remove_backend("done")
    catalog.remove_backend("never_added")
    _settle(qtbot, 50)
    assert _finished_count(events) == 1


# ---------------------------------------------------------------------------
# Edge cases (need the follow-up fixes to catalog.py)
# ---------------------------------------------------------------------------


def test_exception_while_registering_still_fires(qtbot, monkeypatch):
    catalog = DeviceCatalog.get_instance()

    def boom() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(catalog, "_connect_to_connection_manager", boom)
    with qtbot.captureExceptions() as exceptions:
        with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
            catalog.add_and_connect_backend(FakeUnifiedBackend(name="exc"))
    assert catalog.is_loading() is False
    assert any("boom" in str(exc) for _, exc, _ in exceptions)


def test_disconnect_backends_while_loading_fires(qtbot, gated):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    backend = gated(name="d")
    catalog.add_and_connect_backend(backend)

    with qtbot.waitSignal(catalog.loading_finished, timeout=1000):
        catalog.disconnect_backends()
    assert catalog.is_loading() is False

    backend.release()
    backend.returned.wait(_GATE_TIMEOUT)
    _settle(qtbot)
    assert _finished_count(events) == 1
    assert catalog.get_device_by_name("d_dev0") is None


def test_disconnect_backends_when_idle_does_not_fire(qtbot):
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    catalog.disconnect_backends()
    _settle(qtbot, 50)
    assert _finished_count(events) == 0


def test_replace_while_loading_old_result_does_not_clear_new_load(qtbot, gated):
    """A stale result for a replaced backend must not mark its replacement as loaded.

    Both loads share the QThreadFuture key ``load_backend_x``, so starting the new
    one cancels the old: ThreadManager blocks until the old worker returns (we
    release it from a timer), and the old result is still delivered afterwards.
    """
    catalog = DeviceCatalog.get_instance()
    events = _record(catalog)
    old = gated(name="x", n_devices=1)
    new = gated(name="x", n_devices=1)
    catalog.add_and_connect_backend(old)
    assert old.started.wait(_GATE_TIMEOUT)  # old worker is really running

    timer = threading.Timer(0.2, old.release)
    timer.start()
    catalog.add_and_connect_backend(new)  # cancels the old worker, waits for it
    timer.join()
    _settle(qtbot)  # deliver the old worker's queued result
    assert catalog.is_loading() is True, "stale result cleared the replacement's flag"
    assert _finished_count(events) == 0
    # (_name_index, not get_device_by_name: that falls back to catalog._backend,
    # which add_backend leaves pointing at the replaced object)
    assert "x_dev0" not in catalog._name_index

    with qtbot.waitSignal(catalog.loading_finished, timeout=5000):
        new.release()
    assert catalog.is_loading() is False
    assert catalog._name_index["x_dev0"] == new._infos[0].id
    _settle(qtbot)
    assert _finished_count(events) == 1


def test_replace_loading_backend_without_reload_fires(qtbot, gated):
    """add_backend() over a loading backend drops its load; that ends loading."""
    catalog = DeviceCatalog.get_instance()
    old = gated(name="y")
    catalog.add_and_connect_backend(old)
    with qtbot.waitSignal(catalog.loading_finished, timeout=1000):
        catalog.add_backend(gated(name="y"))
    assert catalog.is_loading() is False
