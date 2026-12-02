"""Where a story runs: the headless COSMIC sim (``SimHost``) or the user's running app
(``LiveHost``). The runner, checks and evidence tools read devices, run documents and the
window only through a host."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from lightfall.utils.logging import logger


class StoryHost(Protocol):
    #: True for the headless sim: ``sim:`` fields apply and hidden truths are known.
    is_sim: bool
    #: The sim environment (truth providers read it); None live.
    env: Any
    label: str

    @property
    def window(self) -> Any: ...

    def devices(self) -> dict[str, Any]: ...

    def documents(self) -> list[tuple[str, dict]]: ...

    def engine(self) -> Any: ...

    def pump(self, condition: Callable[[], bool], timeout_s: float) -> bool: ...


class _Catalog:
    """What ``StatePoller`` needs: ``get_all_ophyd_devices()``."""

    def __init__(self, host: StoryHost) -> None:
        self._host = host

    def get_all_ophyd_devices(self) -> dict[str, Any]:
        return self._host.devices()


def catalog_of(host: StoryHost) -> _Catalog:
    return _Catalog(host)


class SimHost:
    """A ``SimApp`` (headless main window on the COSMIC sim)."""

    is_sim = True

    def __init__(self, sim: Any) -> None:
        self.sim = sim
        self.env = sim.env
        self.label = f"sim (seed {sim.seed})" if sim.seed else "sim"

    @property
    def window(self) -> Any:
        return self.sim.window

    def devices(self) -> dict[str, Any]:
        return dict(self.sim.env.devices)

    def documents(self) -> list[tuple[str, dict]]:
        return list(self.sim.env.documents)

    def engine(self) -> Any:
        return self.sim.env.engine

    def pump(self, condition: Callable[[], bool], timeout_s: float) -> bool:
        return self.sim.pump(condition, timeout_s)


class DocumentRecorder:
    """Collects the RunEngine's documents between ``start()`` and ``stop()``."""

    def __init__(self) -> None:
        self.documents: list[tuple[str, dict]] = []
        self._engine: Any = None

    def _on_doc(self, name: str, doc: dict) -> None:
        self.documents.append((name, dict(doc)))

    def start(self, run_engine: Any) -> None:
        self._engine = run_engine
        run_engine.sigDocumentYield.connect(self._on_doc)

    def stop(self) -> None:
        if self._engine is None:
            return
        try:
            self._engine.sigDocumentYield.disconnect(self._on_doc)
        except (RuntimeError, TypeError):
            logger.debug("stories: document recorder already disconnected")
        self._engine = None


class LiveHost:
    """The user's running Lightfall: its catalog, main window and engine. Nothing about
    the session (sign-in, permissions, backend) changes for a story run."""

    is_sim = False
    env = None

    def __init__(self, window: Any = None) -> None:
        self._window = window
        self.recorder = DocumentRecorder()
        self.label = f"live app (backend: {self._backend_name()})"

    @staticmethod
    def _backend_name() -> str:
        try:
            from lightfall.devices import DeviceCatalog

            names = sorted({type(d).__module__.split(".")[0] for d in
                            (DeviceCatalog.get_instance().get_all_ophyd_devices() or {}).values()})
            return ", ".join(names) or "no devices"
        except Exception:  # noqa: BLE001
            return "unknown"

    @property
    def window(self) -> Any:
        if self._window is None:
            from lightfall.core.application import LFApplication

            app = LFApplication._instance  # never create one here
            self._window = app.main_window if app is not None else None
        return self._window

    def devices(self) -> dict[str, Any]:
        from lightfall.devices import DeviceCatalog

        return dict(DeviceCatalog.get_instance().get_all_ophyd_devices() or {})

    def documents(self) -> list[tuple[str, dict]]:
        return list(self.recorder.documents)

    def engine(self) -> Any:
        from lightfall.acquire.engine import get_engine

        return get_engine()

    def start_recording(self) -> None:
        from lightfall.acquire import get_run_engine

        self.recorder.start(get_run_engine())

    def stop_recording(self) -> None:
        self.recorder.stop()

    def pump(self, condition: Callable[[], bool], timeout_s: float) -> bool:
        raise RuntimeError("a live story run never pumps the event loop; use signals")
