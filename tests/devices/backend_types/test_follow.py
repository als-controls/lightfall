"""BackendRowsFollower: the live catalog follows the resolved ``device_backends`` rows."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QObject, Signal

from lightfall.devices.backend_types import follow, startup
from lightfall.devices.backend_types.registry import BackendTypeRegistry
from lightfall.devices.backend_types.rows import (
    DEVICE_BACKENDS_KEY,
    BackendRow,
    build_context,
    load_or_migrate,
    rows_to_value,
)
from lightfall.devices.backend_types.startup import install_backend_rows
from tests.devices.backend_types.test_live_apply import LiveCatalog
from tests.devices.backend_types.test_startup import FakeSession


class Catalog(LiveCatalog):
    """Tracks which backends are live, like DeviceCatalog.backends."""

    def __init__(self):
        super().__init__()
        self.backends = {}

    def add_backend(self, backend):
        super().add_backend(backend)
        self.backends[backend.name] = backend

    def add_and_connect_backend(self, backend):
        super().add_and_connect_backend(backend)
        self.backends[backend.name] = backend

    def remove_backend(self, name):
        super().remove_backend(name)
        self.backends.pop(name, None)


class FakePrefs(QObject):
    """The slice of PreferencesManager the follower uses."""

    scopes_changed = Signal(object)
    scopes_settled = Signal()

    def __init__(self, values=None, loading=False):
        super().__init__()
        self.values = dict(values or {})
        self.scopes_loading = loading
        self.subs = {}
        self.writes = []

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value, *, scope=None):
        self.writes.append((key, scope))
        self.put(key, value)

    def put(self, key, value):
        """A resolved value moved (server load, edit, scope switch)."""
        self.values[key] = value
        for slot in list(self.subs.get(key, [])):
            slot(value)

    def subscribe(self, key, slot):
        self.subs.setdefault(key, []).append(slot)

    def unsubscribe(self, key, slot):
        if slot in self.subs.get(key, []):
            self.subs[key].remove(slot)


@pytest.fixture()
def registry():
    BackendTypeRegistry.reset()
    yield BackendTypeRegistry.get_instance()
    BackendTypeRegistry.reset()
    startup._INSTALLER = None
    if follow._FOLLOWER is not None:
        follow._FOLLOWER.stop()
        follow._FOLLOWER = None


def _start(prefs, registry, notify=None):
    """What main._setup_devices does: install the rows read now, then follow."""
    catalog = Catalog()
    rows = load_or_migrate(prefs)
    install_backend_rows(rows, registry=registry, catalog=catalog,
                         ctx=build_context(prefs.get), session=FakeSession(True))
    follower = follow.follow_backend_rows(prefs, catalog=catalog, initial_rows=rows,
                                          debounce_ms=0, notify=notify)
    return catalog, follower


def _value(*rows):
    return rows_to_value(rows)


def test_rows_arriving_after_startup_are_built_and_connected(registry, qtbot):
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: {}})
    catalog, _ = _start(prefs, registry)
    assert catalog.backends == {}

    prefs.put(DEVICE_BACKENDS_KEY, _value(BackendRow("mock", "branch-mock")))

    qtbot.waitUntil(lambda: "branch-mock" in catalog.backends)
    assert [b.name for b in catalog.added_and_connected] == ["branch-mock"]


def test_same_rows_again_do_not_rebuild(registry, qtbot):
    row = BackendRow("mock", "mock")
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: _value(row)})
    catalog, follower = _start(prefs, registry)

    prefs.put(DEVICE_BACKENDS_KEY, _value(row))
    prefs.scopes_changed.emit(object())
    follower.apply_now()

    assert catalog.removed == [] and catalog.added_and_connected == []


def test_edited_row_is_replaced_and_removed_row_dropped(registry, qtbot):
    a, b = BackendRow("mock", "a"), BackendRow("mock", "b")
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: _value(a, b)})
    catalog, follower = _start(prefs, registry)

    prefs.put(DEVICE_BACKENDS_KEY, _value(BackendRow("mock", "a2", id=a.id)))
    follower.apply_now()

    assert sorted(catalog.removed) == ["a", "b"]
    assert list(catalog.backends) == ["a2"]


def test_scope_deactivated_falls_back_to_local_rows(registry, qtbot):
    local = BackendRow("mock", "local-mock")
    server = BackendRow("mock", "branch-mock")
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: _value(local, server)})
    catalog, follower = _start(prefs, registry)
    assert set(catalog.backends) == {"local-mock", "branch-mock"}

    # Logout: the manager re-resolves without the server layer.
    prefs.values[DEVICE_BACKENDS_KEY] = _value(local)
    prefs.scopes_changed.emit(object())
    qtbot.waitUntil(lambda: set(catalog.backends) == {"local-mock"})
    assert catalog.removed == ["branch-mock"]


def test_a_burst_of_changes_applies_once(registry, qtbot, monkeypatch):
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: {}})
    catalog, follower = _start(prefs, registry)
    calls = []
    monkeypatch.setattr(follow, "apply_backend_rows",
                        lambda rows, ctx=None: calls.append(len(rows)) or True)

    prefs.put(DEVICE_BACKENDS_KEY, _value(BackendRow("mock", "a")))
    prefs.put("device_connection_timeout", 9.0)
    prefs.scopes_changed.emit(object())
    prefs.put(DEVICE_BACKENDS_KEY, _value(BackendRow("mock", "a"), BackendRow("mock", "b")))

    qtbot.waitUntil(lambda: bool(calls))
    qtbot.wait(20)
    assert calls == [2]


def test_context_changes_are_passed_through(registry, qtbot, monkeypatch):
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: {}})
    _, follower = _start(prefs, registry)
    seen = []
    monkeypatch.setattr(follow, "apply_backend_rows",
                        lambda rows, ctx=None: seen.append(ctx) or True)

    prefs.put("device_connection_timeout", 12.0)
    follower.apply_now()

    assert seen and seen[0].connection_timeout == 12.0


def test_mode_switch_asks_for_restart_once(registry, qtbot, monkeypatch):
    notes = []
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: {}})
    _, follower = _start(prefs, registry, notify=lambda *a: notes.append(a))
    monkeypatch.setattr(follow, "apply_backend_rows", lambda rows, ctx=None: False)

    prefs.put(DEVICE_BACKENDS_KEY, _value(BackendRow("mock", "x")))
    follower.apply_now()
    prefs.scopes_changed.emit(object())
    follower.apply_now()

    assert len(notes) == 1 and notes[0][0] == "Restart needed"


def test_no_legacy_migration_while_scopes_load(registry, qtbot):
    # Fresh console, nothing local: migrating now would save a mock row to the
    # local layer, which then merges into the server's rows forever.
    prefs = FakePrefs(loading=True)

    assert load_or_migrate(prefs) == []
    assert prefs.writes == []


def test_waits_for_settled_then_applies(registry, qtbot):
    prefs = FakePrefs({DEVICE_BACKENDS_KEY: {}}, loading=True)
    catalog, follower = _start(prefs, registry)
    rows = _value(BackendRow("mock", "branch-mock"))

    prefs.values[DEVICE_BACKENDS_KEY] = rows
    follower.apply_now()  # still loading: nothing yet
    assert catalog.backends == {}

    prefs.scopes_loading = False
    prefs.scopes_settled.emit()
    qtbot.waitUntil(lambda: "branch-mock" in catalog.backends)


def test_migrates_once_scopes_settle_with_no_rows_anywhere(registry, qtbot):
    prefs = FakePrefs(loading=True)
    catalog, _ = _start(prefs, registry)
    assert prefs.writes == []

    prefs.scopes_loading = False
    prefs.scopes_settled.emit()

    qtbot.waitUntil(lambda: prefs.writes == [(DEVICE_BACKENDS_KEY, "local")])
    qtbot.waitUntil(lambda: "mock" in catalog.backends)


# ── with the real PreferencesManager and a slow scope fetch ──────────────────


@pytest.fixture()
def slow_scopes(qapp, tmp_path, monkeypatch):
    monkeypatch.delenv("LIGHTFALL_SCOPES_DISABLED", raising=False)
    import lightfall.ui.preferences.scoped_backend as sb
    from lightfall.ui.preferences.manager import PreferencesManager
    from tests.ui.preferences.test_scoped_backend import Deferred, Server

    server, runner = Server(), Deferred()

    def fake_build(local, *, identity, bind, user_preferences):
        from lightfall.scopes.cache import SnapshotCache
        from lightfall.scopes.journal import WriteJournal

        return sb.ScopedBackend(local, client=server, cache=SnapshotCache(tmp_path / "c"),
                                journal=WriteJournal(tmp_path / "j.json"), bind=bind,
                                identity=identity, user_preferences=user_preferences,
                                run=runner, notify=lambda *a: None, poll_ms=0)

    monkeypatch.setattr(sb, "build_scoped_backend", fake_build)
    PreferencesManager.reset()
    manager = PreferencesManager.get_instance()
    yield manager, server, runner
    manager.deactivate_scopes()
    PreferencesManager.reset()


def test_slow_scope_fetch_still_builds_server_rows(registry, slow_scopes, qtbot):
    manager, server, runner = slow_scopes
    row = BackendRow("mock", "branch-mock")
    server.rows[("beamline:7.0.1", DEVICE_BACKENDS_KEY)] = (_value(row), 1)
    before_local = manager.layer_value(DEVICE_BACKENDS_KEY, "local")

    assert manager.activate_scopes("u1", "beamline:7.0.1") is True
    assert manager.scopes_loading
    catalog, _ = _start(manager, registry)
    assert "branch-mock" not in catalog.backends
    assert manager.layer_value(DEVICE_BACKENDS_KEY, "local") == before_local  # no migration

    runner.run_all()  # the fetch lands

    assert not manager.scopes_loading
    qtbot.waitUntil(lambda: "branch-mock" in catalog.backends)

    manager.deactivate_scopes()
    qtbot.waitUntil(lambda: "branch-mock" not in catalog.backends)
