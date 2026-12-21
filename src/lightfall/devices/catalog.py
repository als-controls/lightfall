"""Device catalog providing unified access to device backends.

The DeviceCatalog is the main interface for device management in NCS.
It provides a facade over one or more device backends, offering a
consistent API regardless of the underlying storage mechanism.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from loguru import logger
from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.devices.base import DeviceBackend
from lightfall.devices.model import (
    DeviceCategory,
    DeviceConfiguration,
    DeviceInfo,
    DeviceSnapshot,
    DeviceState,
    DeviceStatus,
    MaintenanceRecord,
)
from lightfall.utils.threads import QThreadFuture

if TYPE_CHECKING:
    pass


class DeviceCatalog(QObject):
    """Singleton catalog providing unified device access.

    DeviceCatalog is the primary interface for all device operations
    in NCS. It manages one or more device backends and provides:

    - Unified API for device CRUD operations
    - Device state monitoring and caching
    - Configuration management
    - Maintenance history tracking
    - Device snapshots for state capture/restore
    - Qt signals for state changes

    Signals:
        device_added: Emitted when a device is added.
        device_removed: Emitted when a device is removed.
        device_updated: Emitted when device info changes.
        device_state_changed: Emitted when device state changes.
        backend_connected: Emitted when a backend connects.
        backend_disconnected: Emitted when a backend disconnects.
        loading_finished: Emitted when the last in-flight backend load ends (loaded,
            failed or removed) and none is left loading. Devices are registered by
            then; their connections may still be in progress (device_connected).
            Fires again whenever a later backend load ends, so it may fire more
            than once; reload_backends() does not fire it.

    Example:
        >>> catalog = DeviceCatalog.get_instance()
        >>> catalog.set_backend(MockBackend())
        >>> catalog.connect_backends()
        >>> motors = catalog.list_devices(category=DeviceCategory.MOTOR)
        >>> motor = catalog.get_device_by_name("motor")
    """

    _instance: ClassVar[DeviceCatalog | None] = None
    _lock = threading.RLock()

    # Signals
    device_added = Signal(object)  # DeviceInfo
    device_removed = Signal(str)  # device_id as string
    device_updated = Signal(object)  # DeviceInfo
    device_state_changed = Signal(str, object)  # device_id, DeviceState
    device_connecting = Signal(str)  # device_id — connection started
    device_connected = Signal(str)  # device_id — connection succeeded
    device_connection_failed = Signal(str, str)  # device_id, error message
    backend_connected = Signal(str)  # backend name
    backend_disconnected = Signal(str)  # backend name
    loading_finished = Signal()  # no backend load in flight any more

    def __init__(self, parent: QObject | None = None) -> None:
        """Initialize the device catalog.

        Args:
            parent: Optional Qt parent.
        """
        super().__init__(parent)
        self._backend: DeviceBackend | None = None  # primary/legacy
        self._backends: dict[str, DeviceBackend] = {}  # all active backends
        self._connection_manager_connected = False
        self._device_backend_map: dict[UUID, str] = {}  # device_id -> backend name
        self._device_cache: dict[UUID, DeviceInfo] = {}
        self._name_index: dict[str, UUID] = {}
        self._scope_backend_map: dict[str, str] = {}
        # Backend names whose load pipeline is in flight / has completed, so a
        # backend added early (plugin loader) isn't loaded again by
        # connect_backends() at startup.
        self._loading_backends: set[str] = set()
        self._loaded_backends: set[str] = set()
        # device_id -> consecutive read failures (see record_read_failure)
        self._read_failures: dict[UUID, int] = {}

    def is_loading(self) -> bool:
        """True while any backend's load pipeline is in flight.

        When this is False, every backend added so far has registered its devices
        (or failed); wait for :attr:`loading_finished` otherwise.
        """
        return bool(self._loading_backends)

    def _emit_loading_finished_if_idle(self) -> None:
        if not self._loading_backends:
            self.loading_finished.emit()

    @classmethod
    def get_instance(cls) -> DeviceCatalog:
        """Get the singleton instance.

        Returns:
            The DeviceCatalog singleton.
        """
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Reset the singleton instance (for testing)."""
        with cls._lock:
            if cls._instance is not None:
                cls._instance.disconnect_backends()
            cls._instance = None

    # === Backend Management ===

    @property
    def backend(self) -> DeviceBackend | None:
        """Get the primary backend (legacy compatibility)."""
        return self._backend

    @property
    def backends(self) -> dict[str, DeviceBackend]:
        """Get all registered backends."""
        return dict(self._backends)

    @property
    def is_connected(self) -> bool:
        """Check if any backend is connected."""
        return any(b.is_connected for b in self._backends.values())

    def set_backend(self, backend: DeviceBackend) -> None:
        """Set the device backend (legacy single-backend API).

        Clears all existing backends and adds this one.

        Args:
            backend: The backend to use.
        """
        self.disconnect_backends()
        self._backend = backend
        self._backends[backend.name] = backend
        logger.info("Device catalog backend set to: {}", backend.name)

    def add_backend(self, backend: DeviceBackend) -> None:
        """Add a backend to the catalog.

        Multiple backends can be active simultaneously. Devices from all
        connected backends are merged into a single unified view.

        Args:
            backend: The backend to add.
        """
        if self._backend is None:
            self._backend = backend  # first one becomes primary
        replaced_loading = False
        if self._backends.get(backend.name) is not backend:
            # A different object under this name hasn't been loaded yet.
            replaced_loading = backend.name in self._loading_backends
            self._loading_backends.discard(backend.name)
            self._loaded_backends.discard(backend.name)
        self._backends[backend.name] = backend
        if replaced_loading:
            # Deferred: add_and_connect_backend starts the replacement's load
            # right after this, and that must not look like loading finished.
            QTimer.singleShot(0, self._emit_loading_finished_if_idle)
        logger.info("Added device backend: {}", backend.name)

    def add_and_connect_backend(self, backend: DeviceBackend) -> None:
        """Add a backend after startup and load+connect it via the unified pipeline.

        The backend is registered synchronously. Then ``_load_and_connect_backend``
        is called: metadata loads on a worker thread; device registration,
        ``backend_connected``, and ``DeviceConnectionManager.connect_devices``
        all run back on the main thread.
        """
        self.add_backend(backend)
        self._load_and_connect_backend(backend)

    def _load_and_connect_backend(self, backend: DeviceBackend) -> None:
        """Unified pipeline (startup AND late): load metadata on a worker, then on
        the main thread register devices + emit device_added, then concurrently
        instantiate+connect via DeviceConnectionManager.connect_devices.

        Step 1 (worker): optionally call backend.connect() if not yet connected,
        then call backend.load_metadata() -- exceptions propagate to _on_error (suppresses backend_connected).

        Step 2 (main-thread callback): register the infos in the catalog's cache
        structures (_device_cache / _name_index / _device_backend_map); ensure the
        connection manager is wired; emit backend_connected and device_added for
        each new device.

        Step 3 (still main thread): DeviceConnectionManager.connect_devices drives
        per-device CONNECTING → CONNECTED/FAILED via the existing
        _on_device_connected/_on_device_failed handlers.

        Idempotent per backend: a backend that is already loading or loaded is
        skipped. Loading twice rebuilt the backend's DeviceInfo objects with new
        UUIDs while the catalog kept the first set, so the backend and the
        catalog disagreed about which object was the live device.
        """
        if backend.name in self._loading_backends or backend.name in self._loaded_backends:
            logger.debug(
                "Device backend '{}' already loading/loaded; skipping reload", backend.name
            )
            return
        self._loading_backends.add(backend.name)

        def _worker() -> list[DeviceInfo]:
            """Run on a background thread: connect backend (if needed) + load metadata.

            Exceptions from connect() are swallowed (backend may already be up).
            Exceptions from load_metadata() propagate so QThreadFuture routes them
            to _on_error -- a failed load must NOT emit backend_connected.
            """
            if hasattr(backend, "connect") and not backend.is_connected:
                try:
                    backend.connect()
                except Exception as exc:
                    logger.warning(
                        "Backend \'{}\' connect() raised during load pipeline: {}",
                        backend.name,
                        exc,
                    )
            # Do NOT catch load_metadata() -- let it propagate to _on_error
            return backend.load_metadata()

        def _on_loaded(infos: list[DeviceInfo]) -> None:
            """Main-thread callback (success path only): register devices, wire signals,
            kick connect_devices.  Called even for an empty list (backend connected but
            has no devices) -- the key invariant is that NO exception was raised.
            """
            if self._backends.get(backend.name) is not backend:
                # Removed (or replaced) while loading. Leave the flags alone: a
                # replacement under the same name may be loading now, and
                # remove_backend/add_backend already announced this one's end.
                return
            self._loading_backends.discard(backend.name)
            try:
                self._register_loaded_backend(backend, infos)
            finally:
                self._emit_loading_finished_if_idle()

        def _on_error(exc: Exception) -> None:
            """Main-thread error handler for a failed backend load.

            A backend whose load_metadata() raised must NOT emit backend_connected
            and must NOT register any devices -- the pre-refactor contract.
            """
            logger.error(
                "Backend \'{}\' failed to load: {}",
                backend.name,
                exc,
            )
            if self._backends.get(backend.name) is not backend:
                return  # removed/replaced while loading; see _on_loaded
            self._loading_backends.discard(backend.name)  # retryable
            # Do NOT emit backend_connected; do NOT register devices; do NOT
            # call connect_devices.  The backend remains in _backends so the
            # caller can retry, but it contributes no devices to the catalog.
            self._emit_loading_finished_if_idle()

        future = QThreadFuture(
            _worker,
            callback_slot=_on_loaded,
            except_slot=_on_error,
            key=f"load_backend_{backend.name}",
            name=f"load_{backend.name}",
        )
        future.start()

    def _register_loaded_backend(self, backend: DeviceBackend, infos: list[DeviceInfo]) -> None:
        """Main thread: register a loaded backend's devices and kick off connections."""
        self._loaded_backends.add(backend.name)
        # Register each info into the catalog structures; track which ones
        # actually made it into the cache (skipped on name/id conflict).
        registered: list[DeviceInfo] = []
        before = set(self._device_cache.keys())
        for info in infos:
            if info.name in self._name_index:
                logger.warning(
                    "Device name \'{}\' from backend \'{}\' conflicts with existing device, skipping",
                    info.name,
                    backend.name,
                )
                continue
            self._device_cache[info.id] = info
            self._name_index[info.name] = info.id
            self._device_backend_map[info.id] = backend.name
            registered.append(info)

        new_ids = set(self._device_cache.keys()) - before

        # Wire the connection manager before emitting any signals so that
        # _on_device_connected/_on_device_failed are in place when
        # connect_devices fires its first signal.
        self._connect_to_connection_manager()

        # backend_connected first, then device_added for each new device
        self.backend_connected.emit(backend.name)
        for device_id in new_ids:
            device = self._device_cache.get(device_id)
            if device is not None:
                self.device_added.emit(device)

        logger.info(
            "Device backend \'{}\' loaded ({} devices, {} new)",
            backend.name,
            len(self._device_cache),
            len(new_ids),
        )

        # Step 3: kick off concurrent instantiation + connection for the
        # devices that were actually registered (not skipped due to conflicts).
        # Disabled devices are not instantiated; enabling one does it later.
        for info in registered:
            if not info.active and info._state is None:
                info._state = DeviceState(
                    device_id=info.id, status=DeviceStatus.INACTIVE, connected=False
                )
        to_connect = [info for info in registered if info.active]
        if registered:  # an all-disabled batch still announces completion
            timeout = getattr(backend, "connection_timeout", None)
            try:
                from lightfall.devices.connection_manager import DeviceConnectionManager

                manager = DeviceConnectionManager.get_instance()
                manager.connect_devices(backend, to_connect, timeout=timeout)
            except Exception as exc:
                logger.error(
                    "connect_devices failed for backend \'{}\': {}",
                    backend.name,
                    exc,
                )

    def remove_backend(self, name: str) -> None:
        """Remove a backend by name.

        Args:
            name: Backend name to remove.
        """
        backend = self._backends.pop(name, None)
        was_loading = name in self._loading_backends
        self._loading_backends.discard(name)
        self._loaded_backends.discard(name)
        if was_loading:
            self._emit_loading_finished_if_idle()
        if backend is None:
            return
        if backend.is_connected:
            backend.disconnect()
            self.backend_disconnected.emit(name)

        # Remove devices owned by this backend
        to_remove = [did for did, bn in self._device_backend_map.items() if bn == name]
        for did in to_remove:
            device = self._device_cache.pop(did, None)
            if device and device.name in self._name_index:
                del self._name_index[device.name]
            del self._device_backend_map[did]
            self.device_removed.emit(str(did))

        if self._backend is backend:
            self._backend = next(iter(self._backends.values()), None)

        logger.info("Removed device backend: {}", name)

    def connect_backends(self) -> bool:
        """Connect all registered backends via the unified load pipeline.

        Note:
            Named ``connect_backends`` (not ``connect``) to avoid shadowing
            :meth:`QObject.connect`; overriding that name breaks every
            ``signal.connect(...)`` on this object under PySide6.

        Each backend's metadata load and device instantiation run off the UI
        thread; this method returns immediately once workers are enqueued.

        Returns:
            True if at least one backend is registered (workers enqueued).

        Backends already loading or loaded (e.g. added earlier with
        :meth:`add_and_connect_backend`) are skipped.
        """
        if not self._backends:
            logger.error("No backend configured")
            return False

        for backend in list(self._backends.values()):
            self._load_and_connect_backend(backend)

        logger.info("Device catalog connect() enqueued {} backend(s)", len(self._backends))
        return True

    def disconnect_backends(self) -> None:
        """Disconnect all backends.

        Named ``disconnect_backends`` (not ``disconnect``) to avoid shadowing
        :meth:`QObject.disconnect`.
        """
        # Cancel any pending connections
        self._disconnect_from_connection_manager()

        for name, backend in list(self._backends.items()):
            if backend.is_connected:
                backend.disconnect()
                self.backend_disconnected.emit(name)

        was_loading = bool(self._loading_backends)
        self._backends.clear()
        self._backend = None
        self._loading_backends.clear()
        self._loaded_backends.clear()
        self._read_failures.clear()
        self._device_cache.clear()
        self._name_index.clear()
        self._device_backend_map.clear()
        logger.info("Device catalog disconnected")
        if was_loading:
            self._emit_loading_finished_if_idle()

    def _connect_to_connection_manager(self) -> None:
        """Connect to DeviceConnectionManager signals for background updates."""
        if self._connection_manager_connected:
            return

        try:
            from lightfall.devices.connection_manager import DeviceConnectionManager

            manager = DeviceConnectionManager.get_instance()
            manager.device_connecting.connect(self._on_device_connecting)
            manager.device_connected.connect(self._on_device_connected)
            manager.device_failed.connect(self._on_device_failed)
            self._connection_manager_connected = True
            logger.debug("Connected to DeviceConnectionManager")
        except Exception as e:
            logger.warning("Failed to connect to DeviceConnectionManager: {}", e)

    def _disconnect_from_connection_manager(self) -> None:
        """Disconnect from DeviceConnectionManager and cancel pending connections."""
        if not self._connection_manager_connected:
            return

        try:
            from lightfall.devices.connection_manager import DeviceConnectionManager

            manager = DeviceConnectionManager.get_instance()
            manager.cancel_all()
            manager.device_connecting.disconnect(self._on_device_connecting)
            manager.device_connected.disconnect(self._on_device_connected)
            manager.device_failed.disconnect(self._on_device_failed)
            self._connection_manager_connected = False
        except Exception as e:
            logger.debug("Error disconnecting from ConnectionManager: {}", e)

    def _on_device_connecting(self, device_id_str: str) -> None:
        """Handle device connection started."""
        try:
            device_id = UUID(device_id_str)
            device = self._device_cache.get(device_id)
            if device and device._state:
                device._state.status = DeviceStatus.CONNECTING
                self.device_state_changed.emit(device_id_str, device._state)
            self.device_connecting.emit(device_id_str)
        except Exception as e:
            logger.debug("Error handling device_connecting: {}", e)

    def _on_device_connected(self, result: Any) -> None:
        """Handle successful device connection from ConnectionManager."""
        try:
            from lightfall.devices.connection_manager import ConnectionResult

            if not isinstance(result, ConnectionResult):
                return

            device = self._device_cache.get(result.device_id)
            if device is None:
                return

            if not device.active:
                # Disabled while the connection was in flight: don't keep it.
                self._dispose_ophyd(device, result.ophyd_device)
                return

            # Update device with ophyd instance
            device._ophyd_device = result.ophyd_device
            device._state = DeviceState(
                device_id=device.id,
                status=DeviceStatus.ONLINE,
                connected=True,
            )

            self.device_state_changed.emit(str(result.device_id), device._state)
            self.device_connected.emit(str(result.device_id))
            logger.debug("Device '{}' connected via ConnectionManager", device.name)

        except Exception as e:
            logger.warning("Error handling device_connected: {}", e)

    def _on_device_failed(self, result: Any) -> None:
        """Handle failed device connection from ConnectionManager."""
        try:
            from lightfall.devices.connection_manager import ConnectionResult, ConnectionState

            if not isinstance(result, ConnectionResult):
                return

            device = self._device_cache.get(result.device_id)
            if device is None:
                return

            # Always record the failure. A guard here used to keep a CONNECTING
            # state "for the CA tunnel retry", but _on_device_connecting marks
            # every attempt after the first CONNECTING, so a failed retry left
            # the device stuck there.
            if result.state == ConnectionState.TIMEOUT:
                status = DeviceStatus.OFFLINE
            else:
                status = DeviceStatus.ERROR

            device._state = DeviceState(
                device_id=device.id,
                status=status,
                connected=False,
            )

            self.device_state_changed.emit(str(result.device_id), device._state)
            self.device_connection_failed.emit(
                str(result.device_id), result.error or "Unknown error"
            )

        except Exception as e:
            logger.warning("Error handling device_failed: {}", e)

    def _load_backend_devices(self, backend: DeviceBackend) -> None:
        """Load devices from a backend into the cache."""
        for device in backend.get_all_devices():
            if device.name in self._name_index:
                # Name conflict — prefix with backend name
                logger.warning(
                    "Device name '{}' from backend '{}' conflicts with existing device, skipping",
                    device.name,
                    backend.name,
                )
                continue
            self._device_cache[device.id] = device
            self._name_index[device.name] = device.id
            self._device_backend_map[device.id] = backend.name

    def _rebuild_cache(self) -> None:
        """Rebuild the device cache from all backends."""
        self._device_cache.clear()
        self._name_index.clear()
        self._device_backend_map.clear()

        for backend in self._backends.values():
            if backend.is_connected:
                self._load_backend_devices(backend)

        logger.debug("Rebuilt device cache with {} devices", len(self._device_cache))

    def reload_backends(self) -> bool:
        """Reload every backend from its source and resync the cache.

        This drives the user-facing "refresh" so out-of-band edits
        (e.g. someone editing the happi JSON) propagate. Each backend's
        reload() is expected to preserve live ophyd instances by name,
        so the cache rebuild here is safe to do without tearing down
        active connections.

        Returns:
            True if at least one backend supported reload.
        """
        any_reloaded = self._reload_sources()
        self._resync_after_reload()
        return any_reloaded

    def reload_backends_async(self, callback: Any = None) -> QThreadFuture:
        """:meth:`reload_backends` with the source reads on a worker thread.

        Backend ``reload()`` can be slow I/O (CSM re-fetches its instantiables
        over HTTP), so it runs off the GUI thread; the cache rebuild and the
        ``device_added``/``device_removed`` signals then run back on the main
        thread. ``callback(any_reloaded)`` runs on the main thread afterwards.
        """

        def _on_done(any_reloaded: bool) -> None:
            self._resync_after_reload()
            if callback is not None:
                callback(any_reloaded)

        def _on_error(exc: Exception) -> None:
            logger.error("Device backend reload failed: {}", exc)
            self._resync_after_reload()
            if callback is not None:
                callback(False)

        future = QThreadFuture(
            self._reload_sources,
            callback_slot=_on_done,
            except_slot=_on_error,
            key="reload_device_backends",
            name="reload_device_backends",
        )
        future.start()
        return future

    def _reload_sources(self) -> bool:
        """Re-read every connected backend's source. Safe off the GUI thread."""
        any_reloaded = False
        for name, backend in list(self._backends.items()):
            if not backend.is_connected:
                continue
            try:
                if backend.reload():
                    any_reloaded = True
                    logger.info("Reloaded backend: {}", name)
            except Exception as e:
                logger.error("Error reloading backend '{}': {}", name, e)
        return any_reloaded

    def _resync_after_reload(self) -> None:
        """Rebuild the cache and emit add/remove signals. Main thread only."""
        # Snapshot pre-reload name -> id map so we can emit add/remove
        # signals (carrying UUID strings per existing contract) for
        # entries that appeared or disappeared.
        old_name_ids = dict(self._name_index)
        self._rebuild_cache()
        new_names = set(self._name_index.keys())

        for added in new_names - old_name_ids.keys():
            device = self._device_cache.get(self._name_index[added])
            if device is not None:
                self.device_added.emit(device)
        for removed in old_name_ids.keys() - new_names:
            self.device_removed.emit(str(old_name_ids[removed]))

    # === On-Demand Connection ===

    def request_device_connection(self, device_id: UUID | str) -> bool:
        """Request connection for a device that hasn't been instantiated yet.

        Use this for on-demand connection when instantiate_mode is "none".
        If the device is already connected or connecting, this is a no-op.

        Args:
            device_id: Device ID to connect.

        Returns:
            True if connection was requested, False if already connected or not found.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        device = self._device_cache.get(device_id)
        if device is None:
            logger.warning("Cannot connect unknown device: {}", device_id)
            return False

        # Skip if already connected
        if device._ophyd_device is not None:
            return False

        # Skip if already connecting
        if device._state and device._state.status == DeviceStatus.CONNECTING:
            return False

        # Check if we have a happi result stored
        happi_result = device.metadata.get("_happi_result")
        if happi_result is None:
            logger.warning(
                "Device '{}' has no happi result for on-demand connection",
                device.name,
            )
            return False

        try:
            from lightfall.devices.connection_manager import DeviceConnectionManager

            manager = DeviceConnectionManager.get_instance()
            manager.connect_device(device, happi_result)
            return True

        except Exception as e:
            logger.error("Failed to request device connection: {}", e)
            return False

    def _retry_backend(self, device: DeviceInfo) -> DeviceBackend | None:
        """The device's owning backend, if it can re-instantiate the device."""
        backend = self._backends.get(self._device_backend_map.get(device.id, ""))
        if backend is None:
            return None
        if type(backend).instantiate is DeviceBackend.instantiate:
            return None  # still on the legacy path; base instantiate() raises
        return backend

    def can_retry_device(self, device_id: UUID | str) -> bool:
        """Whether :meth:`retry_device_connection` would retry this device.

        True for an active device in OFFLINE or ERROR whose backend can build
        it again (any backend on the unified load path: CSM, happi, BCS, mock)
        or that carries a stashed happi result.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        device = self._device_cache.get(device_id)
        if device is None or not device.active:
            return False
        if device._state is None or device._state.status not in (
            DeviceStatus.ERROR,
            DeviceStatus.OFFLINE,
        ):
            return False
        return (
            self._retry_backend(device) is not None
            or device.metadata.get("_happi_result") is not None
        )

    def retry_device_connection(self, device_id: UUID | str) -> bool:
        """Retry a failed device connection.

        Goes through the owning backend's ``instantiate`` (the same path as the
        initial load), so it works for every backend on the unified pipeline;
        falls back to the stashed happi result for anything else.

        Args:
            device_id: Device ID to retry.

        Returns:
            True if retry was requested, False if not applicable.
        """
        if not self.can_retry_device(device_id):
            return False
        if isinstance(device_id, str):
            device_id = UUID(device_id)
        device = self._device_cache[device_id]

        try:
            from lightfall.devices.connection_manager import DeviceConnectionManager

            manager = DeviceConnectionManager.get_instance()
            backend = self._retry_backend(device)
            if backend is not None:
                timeout = getattr(backend, "connection_timeout", None)
                manager.connect_devices(backend, [device], timeout=timeout)
            else:
                manager.retry_connection(device, device.metadata["_happi_result"])
            return True

        except Exception as e:
            logger.error("Failed to retry device connection: {}", e)
            return False

    def reconnect_failed_devices(
        self,
        timeout: float = 15.0,
        callback: Any = None,
    ) -> tuple[int, int]:
        """Reconnect all failed devices across all backends.

        Args:
            timeout: Per-device connection timeout in seconds.
            callback: Optional callable(device_name, success) for progress.

        Returns:
            Tuple of (total_connected, total_failed).
        """
        total_connected = 0
        total_failed = 0

        # Snapshot: this runs on the ca-tunnel-retry worker thread while the
        # main thread may still be adding backends during startup (see
        # add_and_connect_backend). Iterating the live dict would raise
        # "dictionary changed size during iteration".
        for _name, backend in list(self._backends.items()):
            if hasattr(backend, "reconnect_failed_devices"):
                connected, failed = backend.reconnect_failed_devices(
                    timeout=timeout, callback=callback,
                )
                total_connected += connected
                total_failed += failed

                # Emit signals for state changes
                for device in backend.list_devices():
                    if device._state:
                        if device._state.connected:
                            self.device_connected.emit(str(device.id))
                        elif device._state.status in (DeviceStatus.OFFLINE, DeviceStatus.ERROR):
                            self.device_state_changed.emit(str(device.id), device._state)

        return (total_connected, total_failed)

    # === Device Access ===

    def get_device(self, device_id: UUID | str) -> DeviceInfo | None:
        """Get a device by ID.

        Args:
            device_id: Device UUID or string representation.

        Returns:
            DeviceInfo or None if not found.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        # Check cache first
        if device_id in self._device_cache:
            return self._device_cache[device_id]

        # Fall back to backend
        if self._backend:
            device = self._backend.get_device(device_id)
            if device:
                self._device_cache[device_id] = device
                self._name_index[device.name] = device_id
            return device

        return None

    def get_device_by_name(self, name: str) -> DeviceInfo | None:
        """Get a device by name.

        Args:
            name: Device name.

        Returns:
            DeviceInfo or None if not found.
        """
        # Check index first
        if name in self._name_index:
            return self._device_cache.get(self._name_index[name])

        # Fall back to backend
        if self._backend:
            device = self._backend.get_device_by_name(name)
            if device:
                self._device_cache[device.id] = device
                self._name_index[device.name] = device.id
            return device

        return None

    def get_device_by_prefix(self, prefix: str) -> DeviceInfo | None:
        """Get a device by connection prefix.

        Args:
            prefix: Connection prefix (e.g., EPICS PV prefix).

        Returns:
            DeviceInfo or None if not found.

        Searches the catalog's own devices first, as :meth:`list_devices` does.
        Those are the live objects with ophyd instances. When two backends
        define a device under the same name, only the copy the catalog loaded
        has an instance. On 2026-12-18 the csm and happi backends both defined
        BL701:acr01:m3-m6. Asking only the primary backend returned the skipped
        happi copy, which has ``ophyd_device=None``, so the 7.0.1.1 exchanger
        could not resolve those axes.
        """
        fallback: DeviceInfo | None = None
        for d in self._merged_devices():
            if d.prefix != prefix:
                continue
            if d.ophyd_device is not None:
                return d
            fallback = fallback or d
        if fallback is not None:
            return fallback
        if self._backend:
            return self._backend.get_device_by_prefix(prefix)
        return None

    def _backend_for_device(self, device_id: UUID) -> DeviceBackend | None:
        """Get the backend that owns a device."""
        name = self._device_backend_map.get(device_id)
        if name:
            return self._backends.get(name)
        return self._backend

    def _merged_devices(self) -> list[DeviceInfo]:
        """Every device, one per name, as the catalog holds it.

        Devices registered in the catalog cache come first (these are the live
        objects with ophyd instances and state). Devices a connected backend
        holds that the catalog hasn't registered (e.g. a backend added with
        :meth:`add_backend` but not yet loaded) are appended, except when a
        device of the same name is already present: that is a duplicate the
        load pipeline skipped (same happi file configured twice, or a stale
        copy from a second load) and listing it shows a phantom device with no
        state.
        """
        results: list[DeviceInfo] = list(self._device_cache.values())
        seen_names = {d.name for d in results}
        seen_ids = set(self._device_cache.keys())
        for backend in list(self._backends.values()):
            if not backend.is_connected:
                continue
            for device in backend.get_all_devices():
                if device.id in seen_ids or device.name in seen_names:
                    continue
                seen_ids.add(device.id)
                seen_names.add(device.name)
                results.append(device)
        return results

    def list_devices(
        self,
        category: DeviceCategory | None = None,
        beamline: str | None = None,
        active_only: bool = True,
    ) -> list[DeviceInfo]:
        """List devices with optional filtering.

        Merges results from all connected backends, one entry per device
        name (see :meth:`_merged_devices`).

        Args:
            category: Filter by device category.
            beamline: Filter by beamline.
            active_only: Only return active devices.

        Returns:
            List of matching devices.
        """
        results: list[DeviceInfo] = []
        for d in self._merged_devices():
            if active_only and not d.active:
                continue
            if category and d.category != category:
                continue
            if beamline and d.beamline != beamline:
                continue
            results.append(d)
        return results

    def search_devices(self, query: str) -> list[DeviceInfo]:
        """Search devices by query string across all backends.

        Args:
            query: Search string.

        Returns:
            List of matching devices, one per device name.
        """
        return [d for d in self._merged_devices() if d.matches_search(query)]

    def get_all_devices(self) -> list[DeviceInfo]:
        """Get all devices from all backends, one per device name.

        Returns:
            List of all devices.
        """
        return self._merged_devices()

    # === Device Management ===

    def add_device(self, device: DeviceInfo, backend_name: str | None = None) -> bool:
        """Add a new device.

        Args:
            device: Device to add.
            backend_name: Target backend name. Uses primary if not specified.

        Returns:
            True if successfully added.
        """
        backend = self._backends.get(backend_name) if backend_name else self._backend
        if backend is None:
            return False

        if backend.add_device(device):
            self._device_cache[device.id] = device
            self._name_index[device.name] = device.id
            self._device_backend_map[device.id] = backend.name
            self.device_added.emit(device)
            logger.info("Added device: {} (backend: {})", device.name, backend.name)
            return True

        return False

    def update_device(self, device: DeviceInfo) -> bool:
        """Update an existing device.

        Args:
            device: Device with updated information.

        Returns:
            True if successfully updated.
        """
        backend = self._backend_for_device(device.id)
        if backend is None:
            return False

        if backend.update_device(device):
            old_name = None
            previous = self._device_cache.get(device.id)
            if previous is not None:
                old_name = previous.name
                if old_name != device.name:
                    del self._name_index[old_name]
                # An edit may hand us a fresh DeviceInfo; keep the live object.
                if previous is not device and device._ophyd_device is None:
                    device._ophyd_device = previous._ophyd_device
                    device._state = device._state or previous._state

            self._device_cache[device.id] = device
            self._name_index[device.name] = device.id

            # Disabling drops (and destroys) the live device object so it
            # releases hardware; enabling instantiates it again.
            if not device.active and device._ophyd_device is not None:
                self._release_live_device(device)
            elif device.active and device._ophyd_device is None and (
                device._state is None or device._state.status == DeviceStatus.INACTIVE
            ):
                self._activate_device(device)

            self.device_updated.emit(device)
            logger.info("Updated device: {}", device.name)
            return True

        return False

    # === Activation ===

    def _dispose_ophyd(self, device: DeviceInfo, obj: Any) -> None:
        """Destroy a live ophyd object and have its backend forget any cached copy.

        ophyd's ``destroy()`` is its teardown (releases PVs, subscriptions and,
        for devices that implement it, hardware handles).
        """
        if obj is None or obj is device:  # fake backends use the info itself
            return
        destroy = getattr(obj, "destroy", None)
        if callable(destroy):
            try:
                destroy()
            except Exception as e:
                logger.warning("Error destroying device '{}': {}", device.name, e)
        backend = self._backends.get(self._device_backend_map.get(device.id, ""))
        if backend is not None:
            try:
                backend.release_instance(device, obj)
            except Exception as e:
                logger.debug("release_instance failed for '{}': {}", device.name, e)

    def _release_live_device(self, device: DeviceInfo) -> None:
        """Detach and destroy a device's live ophyd object and mark it INACTIVE."""
        obj = device._ophyd_device
        device._ophyd_device = None
        device._state = DeviceState(
            device_id=device.id, status=DeviceStatus.INACTIVE, connected=False
        )
        self._dispose_ophyd(device, obj)
        logger.info("Released live object for disabled device '{}'", device.name)
        self.device_state_changed.emit(str(device.id), device._state)

    def _activate_device(self, device: DeviceInfo) -> bool:
        """Instantiate a (re-)enabled device through its backend's load path."""
        try:
            from lightfall.devices.connection_manager import DeviceConnectionManager

            manager = DeviceConnectionManager.get_instance()
            self._connect_to_connection_manager()
            backend = self._retry_backend(device)
            if backend is not None:
                timeout = getattr(backend, "connection_timeout", None)
                manager.connect_devices(backend, [device], timeout=timeout)
                return True
            happi_result = device.metadata.get("_happi_result")
            if happi_result is not None:
                manager.retry_connection(device, happi_result)
                return True
        except Exception as e:
            logger.error("Failed to instantiate enabled device '{}': {}", device.name, e)
            return False
        logger.warning("No backend can instantiate enabled device '{}'", device.name)
        return False

    # === Scope Metadata ===

    def get_scope_metadata(self, scope: str) -> dict[str, Any] | None:
        """Query backends in registration order; first non-None answer wins."""
        for backend in self._backends.values():
            try:
                data = backend.get_scope_metadata(scope)
            except Exception as e:
                logger.warning(
                    "Backend '{}' get_scope_metadata failed: {}", backend.name, e
                )
                continue
            if data is not None:
                self._scope_backend_map[scope] = backend.name
                return data
        return None

    def update_scope_metadata(self, scope: str, metadata: dict[str, Any]) -> bool:
        """Write to the backend that owns the scope, else first that accepts."""
        names = []
        owner = self._scope_backend_map.get(scope)
        if owner in self._backends:
            names.append(owner)
        names.extend(n for n in self._backends if n not in names)
        for name in names:
            try:
                if self._backends[name].update_scope_metadata(scope, metadata):
                    self._scope_backend_map[scope] = name
                    return True
            except Exception as e:
                logger.warning(
                    "Backend '{}' update_scope_metadata failed: {}", name, e
                )
        return False

    def mark_device_live(
        self,
        device_id: UUID | str,
        ophyd_device: Any,
        *,
        connected: bool | None = None,
    ) -> bool:
        """Attach a live ophyd instance to a cached device and refresh its state.

        For devices instantiated *outside* the DeviceConnectionManager — e.g.
        injected into the console kernel by a beamline bootstrap — so the
        catalog and UI reflect that they are live instead of staying UNKNOWN.
        Sets the ophyd instance and an ONLINE/CONNECTING state, then emits the
        state-change signals. Unlike :meth:`update_device`, this does NOT write
        through to the backend's persistent store (no happi JSON rewrite); it
        only updates in-memory state and notifies listeners.

        Args:
            device_id: Device UUID or string id.
            ophyd_device: The live ophyd instance to attach.
            connected: Force the connected flag; if None, probe
                ``ophyd_device.connected`` (a freshly instantiated device whose
                CA channels are still connecting reports CONNECTING).

        Returns:
            True if the device was found and updated.
        """
        device = self.get_device(device_id)
        if device is None:
            return False

        if connected is None:
            connected = bool(getattr(ophyd_device, "connected", False))

        device._ophyd_device = ophyd_device
        device._state = DeviceState(
            device_id=device.id,
            status=DeviceStatus.ONLINE if connected else DeviceStatus.CONNECTING,
            connected=connected,
        )

        device_id_str = str(device.id)
        self.device_state_changed.emit(device_id_str, device._state)
        if connected:
            self.device_connected.emit(device_id_str)
        return True

    def remove_device(self, device_id: UUID | str) -> bool:
        """Remove a device.

        Args:
            device_id: Device ID to remove.

        Returns:
            True if successfully removed.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        backend = self._backend_for_device(device_id)
        if backend is None:
            return False

        device = self._device_cache.get(device_id)
        device_name = device.name if device else None

        if backend.remove_device(device_id):
            # Destroy before dropping the backend mapping (_dispose_ophyd uses it).
            if device is not None and device._ophyd_device is not None:
                obj, device._ophyd_device = device._ophyd_device, None
                self._dispose_ophyd(device, obj)
            if device_id in self._device_cache:
                del self._device_cache[device_id]
            if device_name and device_name in self._name_index:
                del self._name_index[device_name]
            self._device_backend_map.pop(device_id, None)

            self.device_removed.emit(str(device_id))
            logger.info("Removed device: {}", device_id)
            return True

        return False

    # === Device State ===

    def get_device_state(self, device_id: UUID | str) -> DeviceState | None:
        """Get the current state of a device.

        Args:
            device_id: Device ID.

        Returns:
            Current device state or None.
        """
        device = self.get_device(device_id)
        if device:
            return device.state
        return None

    def update_device_state(self, device_id: UUID | str, state: DeviceState) -> None:
        """Update the state of a device.

        Args:
            device_id: Device ID.
            state: New device state.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        device = self._device_cache.get(device_id)
        if device:
            device._state = state
            self.device_state_changed.emit(str(device_id), state)

    #: Consecutive failed reads after which a device is marked ERROR.
    READ_FAILURE_THRESHOLD = 3

    def record_read_failure(
        self, device_id: UUID | str, error: BaseException | str
    ) -> DeviceState | None:
        """Note a failed hardware read; mark the device ERROR after repeated failures.

        ophyd's ``connected`` only says the device object is usable. A device
        whose hardware is absent can report connected while every read raises
        (e.g. a lazily-opened camera that is unplugged). Callers that read
        hardware report the outcome here so the status reflects reality.

        Returns:
            The new state if this failure crossed the threshold (or the device
            was already ERROR from reads), else None.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)
        device = self._device_cache.get(device_id)
        if device is None:
            return None
        count = self._read_failures.get(device_id, 0) + 1
        self._read_failures[device_id] = count
        if count < self.READ_FAILURE_THRESHOLD:
            return None
        if count == self.READ_FAILURE_THRESHOLD:
            logger.warning(
                "Device '{}' failed {} consecutive reads; marking ERROR: {}",
                device.name,
                count,
                error,
            )
        state = DeviceState(
            device_id=device.id,
            status=DeviceStatus.ERROR,
            connected=False,
            additional={
                "read_error": str(error),
                "consecutive_read_failures": count,
            },
        )
        device._state = state
        self.device_state_changed.emit(str(device.id), state)
        return state

    def record_read_success(self, device_id: UUID | str) -> None:
        """Note a successful hardware read; clears an ERROR set by read failures."""
        if isinstance(device_id, str):
            device_id = UUID(device_id)
        count = self._read_failures.pop(device_id, 0)
        device = self._device_cache.get(device_id)
        if device is None or count < self.READ_FAILURE_THRESHOLD:
            return
        state = device._state
        if state is not None and "consecutive_read_failures" in state.additional:
            logger.info("Device '{}' readable again; marking ONLINE", device.name)
            device._state = DeviceState(device_id=device.id, status=DeviceStatus.ONLINE, connected=True)
            self.device_state_changed.emit(str(device.id), device._state)

    def refresh_device_state(self, device_id: UUID | str) -> DeviceState | None:
        """Refresh device state from the actual device.

        A read that raises counts toward :meth:`record_read_failure` instead of
        being reported as ONLINE.

        Args:
            device_id: Device ID.

        Returns:
            Updated device state.
        """
        device = self.get_device(device_id)
        if device is None or device.ophyd_device is None:
            return None

        ophyd_dev = device.ophyd_device
        try:
            position = ophyd_dev.position if hasattr(ophyd_dev, "position") else None
            value = ophyd_dev.get() if hasattr(ophyd_dev, "get") else None
        except Exception as e:
            logger.debug("Read failed refreshing state for {}: {}", device.name, e)
            return self.record_read_failure(device.id, e) or device.state

        try:
            self.record_read_success(device.id)
            state = DeviceState(
                device_id=device.id,
                status=DeviceStatus.ONLINE,
                connected=True,
            )
            state.position = position
            state.value = value
            device._state = state
            self.device_state_changed.emit(str(device.id), state)
            return state
        except Exception as e:
            logger.error("Error refreshing device state for {}: {}", device.name, e)
            return None

    # === Ophyd Device Access ===

    def get_ophyd_device(self, name: str) -> Any:
        """Get the ophyd device instance by name.

        Args:
            name: Device name.

        Returns:
            Ophyd device instance or None.
        """
        device = self.get_device_by_name(name)
        if device:
            return device.ophyd_device
        return None

    def get_all_ophyd_devices(self) -> dict[str, Any]:
        """Get all ophyd device instances.

        Returns:
            Dictionary mapping name to ophyd device.
        """
        result = {}
        for device in self._device_cache.values():
            if device.ophyd_device is not None:
                result[device.name] = device.ophyd_device
        return result

    # === Configuration Management ===

    def get_device_configurations(self, device_id: UUID | str) -> list[DeviceConfiguration]:
        """Get all configurations for a device.

        Args:
            device_id: Device ID.

        Returns:
            List of configurations.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        backend = self._backend_for_device(device_id)
        if backend is None:
            return []

        return backend.get_device_configurations(device_id)

    def get_configuration(
        self, device_id: UUID | str, config_name: str
    ) -> DeviceConfiguration | None:
        """Get a specific configuration.

        Args:
            device_id: Device ID.
            config_name: Configuration name.

        Returns:
            Configuration or None.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        backend = self._backend_for_device(device_id)
        if backend is None:
            return None

        return backend.get_configuration(device_id, config_name)

    def save_configuration(self, config: DeviceConfiguration) -> bool:
        """Save a device configuration.

        Args:
            config: Configuration to save.

        Returns:
            True if successful.
        """
        if config.device_id is None:
            return False
        backend = self._backend_for_device(config.device_id)
        if backend is None:
            return False
        return backend.save_configuration(config)

    def delete_configuration(self, config_id: UUID | str) -> bool:
        """Delete a configuration.

        Args:
            config_id: Configuration ID.

        Returns:
            True if successful.
        """
        if isinstance(config_id, str):
            config_id = UUID(config_id)

        # Need to search all backends since we only have config_id
        for backend in self._backends.values():
            if backend.is_connected and backend.delete_configuration(config_id):
                return True
        return False

    # === Maintenance History ===

    def get_maintenance_history(
        self, device_id: UUID | str, limit: int = 100
    ) -> list[MaintenanceRecord]:
        """Get maintenance history for a device.

        Args:
            device_id: Device ID.
            limit: Maximum records to return.

        Returns:
            List of maintenance records.
        """
        if isinstance(device_id, str):
            device_id = UUID(device_id)

        backend = self._backend_for_device(device_id)
        if backend is None:
            return []

        return backend.get_maintenance_history(device_id, limit)

    def add_maintenance_record(self, record: MaintenanceRecord) -> bool:
        """Add a maintenance record.

        Args:
            record: Maintenance record to add.

        Returns:
            True if successful.
        """
        backend = self._backend_for_device(record.device_id)
        if backend is None:
            return False
        return backend.add_maintenance_record(record)

    # === Snapshots ===

    def take_snapshot(
        self,
        name: str,
        device_ids: list[UUID | str] | None = None,
        description: str = "",
        taken_by: str = "",
    ) -> DeviceSnapshot:
        """Take a snapshot of device states.

        Args:
            name: Snapshot name.
            device_ids: Specific devices to snapshot (None = all).
            description: Snapshot description.
            taken_by: Who is taking the snapshot.

        Returns:
            The created snapshot.
        """
        snapshot = DeviceSnapshot(
            name=name,
            description=description,
            taken_by=taken_by,
        )

        # Get devices to snapshot
        if device_ids is None:
            devices = self.get_all_devices()
        else:
            devices = []
            for did in device_ids:
                device = self.get_device(did)
                if device:
                    devices.append(device)

        # Capture states
        for device in devices:
            # Refresh state first
            self.refresh_device_state(device.id)

            if device.state:
                snapshot.device_states[str(device.id)] = device.state

            # Get current configuration
            configs = self.get_device_configurations(device.id)
            if configs:
                # Use the first (default) configuration
                snapshot.device_configs[str(device.id)] = configs[0]

        logger.info(
            "Created snapshot '{}' with {} devices",
            name,
            len(snapshot.device_states),
        )
        return snapshot

    # === Introspection ===

    def get_introspection_data(self) -> dict[str, Any]:
        """Get introspection data for Claude MCP tools.

        Returns:
            Dictionary with catalog information.
        """
        devices = self.get_all_devices()

        # Count by category
        by_category: dict[str, int] = {}
        for device in devices:
            cat = device.category.value
            by_category[cat] = by_category.get(cat, 0) + 1

        return {
            "connected": self.is_connected,
            "backend": self._backend.name if self._backend else None,
            "backends": {
                name: {"connected": b.is_connected, "info": b.get_backend_info()}
                for name, b in self._backends.items()
            },
            "device_count": len(devices),
            "cached_devices": len(self._device_cache),
            "devices_by_category": by_category,
            "devices": [device.to_summary() for device in devices],
        }
