"""Bluesky RunEngine implementation.

Provides a Qt-integrated wrapper around Bluesky's RunEngine.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from bluesky import RunEngine
from bluesky.utils import DuringTask, RunEngineInterrupted, SigintHandler
from PySide6.QtCore import QThread, Signal

from lightfall.acquire.engine.base import BaseEngine, PrioritizedProcedure
from lightfall.acquire.engine.state import EngineState
from lightfall.acquire.engine.waiting_hook import WaitingHookBridge
from lightfall.utils.logging import logger
from lightfall.utils.threads import QThreadFuture, invoke_in_main_thread

# Map Bluesky RunEngine state strings to EngineState
_RE_STATE_MAP: dict[str, EngineState] = {
    "idle": EngineState.IDLE,
    "running": EngineState.RUNNING,
    "paused": EngineState.PAUSED,
    "stopping": EngineState.STOPPING,
    "aborting": EngineState.ABORTING,
}

if TYPE_CHECKING:
    pass

__all__ = ["BlueskyEngine"]


class BlueskyEngine(BaseEngine):
    """Bluesky RunEngine wrapped as an NCS Engine.

    Procedures are Bluesky plan generators (functions yielding Msg objects).
    Output documents follow the Bluesky event model with (name, doc) pairs.

    This class provides:
    - Background thread execution with dedicated asyncio event loop
    - Priority-based plan queuing
    - Qt signals for all state changes
    - Document streaming via signals and callbacks

    Signals (inherited from BaseEngine):
        sigOutput(str, dict): Emitted for each document (name, doc).
        sigStart(): Emitted when a plan starts executing.
        sigFinish(): Emitted when a plan finishes successfully.
        sigPause(): Emitted when execution is paused.
        sigResume(): Emitted when execution resumes.
        sigAbort(): Emitted when execution is aborted.
        sigException(Exception): Emitted when an error occurs.
        sigReady(): Emitted when queue is empty and RE is idle.
        sigStateChanged(str): Emitted on any state change.

    Backward Compatibility:
        sigDocumentYield: Alias for sigOutput.

    Example:
        engine = BlueskyEngine()
        engine.sigOutput.connect(handle_document)
        engine.sigFinish.connect(on_scan_complete)

        # Queue a scan
        from bluesky.plans import scan
        engine(scan([detector], motor, 0, 10, 11))

        # Or with priority (lower = higher priority)
        engine.submit(scan([detector], motor, 0, 10, 11), priority=0)
    """

    # Backward compatibility alias
    sigDocumentYield = Signal(str, dict)

    def __init__(self, *, toast_notifications: bool = True, **kwargs: Any) -> None:
        """Initialize the BlueskyEngine.

        Args:
            toast_notifications: Whether to show toast notifications on run
                completion, abort, and errors. Defaults to True.
            **kwargs: Additional arguments passed to Bluesky's RunEngine.
        """
        super().__init__(name="bluesky", toast_notifications=toast_notifications)

        self._RE: RunEngine | None = None
        self._adopted: bool = False
        # Serializes the worker thread's eager RunEngine creation against a
        # caller-thread adopt(), so the two cannot race to set self._RE (which
        # would otherwise leave an orphan RunEngine + event-loop thread).
        self._re_init_lock = threading.RLock()
        self._re_kwargs = kwargs
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kwargs_callables: set[Callable[[], dict[str, Any]]] = set()
        self._resume_future: QThreadFuture | None = None
        self._interrupt_future: QThreadFuture | None = None
        self._queue_future: QThreadFuture | None = None
        self._waiting_bridge = WaitingHookBridge()
        # Pause settlement. bluesky's RunEngine.__call__ returns (raising
        # RunEngineInterrupted) as soon as a plan pauses, so the engine thread
        # parks in _settle_interrupted() until a GUI-thread control slot
        # records how the pause ended: ("finished" | "aborted" | "error", exc).
        self._pause_settled = threading.Event()
        self._pause_outcome: tuple[str, BaseException | None] | None = None
        self._awaiting_pause = False
        # True from dispatching resume()/stop()/abort()/halt() off-thread
        # until its finished/except slot has run.
        self._control_pending = False

        # Connect sigOutput to sigDocumentYield for backward compatibility
        self.sigOutput.connect(self.sigDocumentYield.emit)

        # Start the queue processing thread
        self._start_queue_processor()

    @property
    def RE(self) -> RunEngine | None:
        """Access the underlying Bluesky RunEngine."""
        return self._RE

    def adopt(self, run_engine: RunEngine) -> None:
        """Adopt an externally-created RunEngine instead of building one.

        Used when another environment (e.g. an NSLS-II profile-collection run
        in the embedded console) has already created a RunEngine that carries
        its own document subscriptions (Kafka, TiledWriter), preprocessors
        (SupplementalData), and metadata store (Redis-backed ``RE.md``). Those
        must be preserved, so this seeds the engine with that exact object
        rather than constructing a fresh one.

        Wires the engine's waiting-hook bridge and document stream onto the
        adopted RE and marks the engine adopted so the background queue
        processor will not create or overwrite it.

        Args:
            run_engine: The already-configured Bluesky RunEngine to drive.
        """
        # Hold the init lock so the worker thread's eager-creation block (which
        # also takes this lock and only creates when self._RE is None) cannot
        # interleave and overwrite the adopted RE. Capture any RE the worker
        # already created so we can dispose it after releasing the lock.
        with self._re_init_lock:
            orphan = self._RE if self._RE is not run_engine else None
            orphan_loop = self._loop if orphan is not None else None

            self._RE = run_engine
            # The adopted RE is driven from the engine worker thread (see
            # _execute_plan), but bluesky's default context_managers install a
            # SigintHandler whose __enter__ calls signal.signal() — which raises
            # "signal only works in main thread of the main interpreter" off the
            # main thread. Strip it, matching the created-RE path's
            # context_managers=[]. Profile-collection builds its RE with the
            # default [SigintHandler], so this is required for CMS.
            run_engine.context_managers = [
                mgr for mgr in run_engine.context_managers
                if not (isinstance(mgr, type) and issubclass(mgr, SigintHandler))
            ]
            run_engine.waiting_hook = self._waiting_bridge
            run_engine.subscribe(lambda name, doc: self._emit_output(name, doc))
            self._adopted = True
            if orphan is not None:
                # The adopted RE manages its own loop; drop our reference to the
                # orphan's loop (disposed below).
                self._loop = None

        logger.info("[bluesky] Adopted external RunEngine")
        self._set_state(EngineState.IDLE)

        if orphan is not None:
            self._dispose_orphan_run_engine(orphan, orphan_loop)

    def shutdown(self, timeout_ms: int = 2000) -> bool:
        """Stop the queue processor thread and its RunEngine event loop.

        Without this the queue-processor thread (and, once a RunEngine has
        been built, the daemon thread running its asyncio loop) are still
        alive when the interpreter starts finalizing, which can crash the
        process with an access violation. Callers that build a ``BlueskyEngine``
        outside the full application lifecycle (e.g. the offscreen panel
        audit) must call this before exiting.

        Returns:
            True if the queue-processor thread stopped within ``timeout_ms``,
            False if it was abandoned still running (see
            ``QThreadFuture.cancel``).
        """
        stopped = True
        if self._queue_future is not None:
            stopped = self._queue_future.cancel(timeout_ms=timeout_ms)
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        return stopped

    def _dispose_orphan_run_engine(
        self,
        orphan: RunEngine,
        loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        """Stop an eagerly-created RunEngine's event loop so its thread exits.

        When ``adopt()`` is called on the long-lived singleton engine, the
        queue-processor thread has usually already built its own RunEngine
        (which starts a background thread running ``loop.run_forever()``).
        Stopping that loop lets the thread return and the orphan be collected.
        """
        try:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            logger.info("[bluesky] Disposed orphan RunEngine created before adopt()")
        except Exception:
            logger.exception("[bluesky] Failed to dispose orphan RunEngine loop")

    @property
    def waiting_bridge(self) -> WaitingHookBridge:
        """Access the waiting hook bridge for connecting progress UI."""
        return self._waiting_bridge

    @property
    def state(self) -> EngineState:
        """Current engine state mapped from Bluesky state."""
        if self._RE is None:
            return EngineState.IDLE

        bs_state = self._RE.state
        mapping = {
            "idle": EngineState.IDLE,
            "running": EngineState.RUNNING,
            "paused": EngineState.PAUSED,
            "stopping": EngineState.STOPPING,
            "aborting": EngineState.ABORTING,
            "panicked": EngineState.ERROR,
        }
        return mapping.get(bs_state, EngineState.IDLE)

    @property
    def state_name(self) -> str:
        """Return Bluesky state string directly for compatibility."""
        if self._RE is None:
            return "unknown"
        return str(self._RE.state)

    @property
    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        """The engine's asyncio event loop.

        bluesky's RunEngine runs this loop continuously on a daemon thread once
        the RunEngine is constructed (in ``_process_queue``). It is the loop the
        RunEngine uses to operate devices, so coroutines scheduled on it via
        ``run_coroutine_threadsafe`` share loop affinity with plan execution.
        Returns ``None`` until the RunEngine has been constructed.
        """
        return self._loop

    @property
    def is_idle(self) -> bool:
        """Check if the RunEngine is idle."""
        return self._RE is not None and self._RE.state == "idle"

    def _start_queue_processor(self) -> None:
        """Start the background thread that processes the plan queue."""
        self._queue_future = QThreadFuture(
            self._process_queue,
            key="bluesky_engine",
            name="Bluesky Engine Processor",
        )
        self._queue_future.start()

    def _process_queue(self) -> None:
        """Background thread loop that processes queued plans.

        On the non-adopted path (when :py:meth:`adopt` was not called) this
        method creates its own asyncio event loop and a fresh RunEngine
        instance. On the adopted path it reuses the externally-provided
        RunEngine that was wired in by :py:meth:`adopt`. In both cases the
        loop then runs indefinitely, processing plans from the priority queue.
        """
        from queue import Empty

        created = False
        # Take the init lock so a concurrent adopt() cannot interleave. Only
        # create our own RE if none has been adopted/created yet — this guard
        # is what lets a late adopt() win without us overwriting it.
        with self._re_init_lock:
            if not self._adopted and self._RE is None:
                # Create dedicated event loop for this thread
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)

                # Create the RunEngine
                run_engine = RunEngine(
                    context_managers=[],
                    during_task=DuringTask(),
                    loop=self._loop,
                    **self._re_kwargs,
                )

                # Wire up waiting hook for device progress tracking
                run_engine.waiting_hook = self._waiting_bridge

                # Subscribe to document stream
                run_engine.subscribe(lambda name, doc: self._emit_output(name, doc))

                self._RE = run_engine
                created = True

        if created:
            logger.info("[bluesky] RunEngine initialized and ready")
            self._set_state(EngineState.IDLE)
        elif self._adopted:
            logger.info("[bluesky] Queue processor using adopted RunEngine")

        # Main processing loop - check for interruption request to allow clean shutdown
        while not QThread.currentThread().isInterruptionRequested():
            try:
                # Block on the priority queue with timeout. Deliberately NOT
                # under the queue lock — remove/priority operations must be
                # able to proceed while this blocks.
                item = self._queue.get(block=True, timeout=0.1)
            except Empty:
                continue

            # The item may have been removed from the queue (or be a stale
            # duplicate left by a priority rebuild) between the blocking
            # get() and now — claim it under the lock or skip it.
            if not self._claim_queued_item(item):
                self._queue.task_done()
                continue

            try:
                self._execute_plan(item)
            except Exception as ex:
                logger.error(
                    "[bluesky] Unhandled exception in queue processor "
                    "for plan '{}': {}",
                    item.name, ex,
                )
                logger.exception(ex)
                self._clear_current_procedure()
                self.sigException.emit(ex)
            finally:
                self._queue.task_done()

        logger.info("[bluesky] RunEngine processor shutting down")

    @staticmethod
    def _checkpoint(plan_name: str, source: str, reason: str) -> None:
        """Record positioner positions as the plan starts (see
        lightfall.acquire.checkpoints). Skipped when nothing moved since the
        last checkpoint; a failure never blocks the plan."""
        try:
            from lightfall.acquire.checkpoints import CheckpointStore

            CheckpointStore.get_instance().capture_if_changed(
                plan_name or "plan", source=source, reason=reason, plan_name=plan_name,
            )
        except Exception:  # noqa: BLE001
            logger.exception("[bluesky] checkpoint before '{}' failed", plan_name)

    def _execute_plan(self, item: PrioritizedProcedure) -> None:
        """Execute a single plan from the queue.

        Args:
            item: The prioritized procedure containing the plan and kwargs.
        """
        plan, kwargs = item.procedure, item.kwargs.copy()

        # Inject metadata from registered callables
        for kwargs_callable in self._kwargs_callables:
            try:
                kwargs.update(kwargs_callable())
            except Exception as ex:
                logger.warning(f"[bluesky] Error in kwargs callable: {ex}")

        # Extract control kwargs that must NOT be forwarded to the RunEngine.
        # `on_complete` is a completion callback (invoked with a success flag
        # once the plan settles), not run metadata. Anything passed through to
        # RunEngine.__call__(**metadata_kw) is folded into the start document,
        # and a function object there cannot be JSON-serialized by Tiled — the
        # run would silently fail to persist.
        on_complete = kwargs.pop("on_complete", None)
        # Position checkpoint control: on by default for every plan; callers
        # that only acquire (camera live view) pass checkpoint=False, and the
        # agent's plan tools pass checkpoint_source="agent".
        take_checkpoint = bool(kwargs.pop("checkpoint", True))
        checkpoint_source = str(kwargs.pop("checkpoint_source", "user"))

        # Defense-in-depth: any remaining callable kwarg would likewise poison
        # the start document and drop the run from Tiled. Strip and warn rather
        # than losing the acquisition.
        for key in [k for k, v in kwargs.items() if callable(v)]:
            logger.warning(
                "[bluesky] Dropping non-serializable kwarg '{}'={!r}; callables "
                "cannot be stored in the run start document",
                key, kwargs[key],
            )
            kwargs.pop(key)

        if take_checkpoint:
            self._checkpoint(item.name, checkpoint_source, str(kwargs.get("reason") or ""))

        self.sigStart.emit()
        self._set_state(EngineState.RUNNING)
        logger.debug(f"[bluesky] Starting plan '{item.name}' with kwargs={kwargs}")

        # RE is guaranteed to exist here - created in _process_queue before this method is called
        assert self._RE is not None

        success = False
        error: BaseException | None = None
        try:
            self._RE(plan, **kwargs)
        except RunEngineInterrupted:
            # Raised both when a plan is stopped/aborted and when it merely
            # pauses (bluesky hands control back at every pause). A paused
            # plan is not finished: hold the queue until it is resumed or
            # stopped, then report the real outcome exactly once.
            outcome, error = self._settle_interrupted()
            if outcome == "finished":
                success = True
                self.sigFinish.emit()
            elif outcome == "error":
                logger.error(f"[bluesky] Error after resuming plan: {error}")
                self.sigException.emit(error)
            else:
                logger.info("[bluesky] Plan was interrupted by user")
                self.sigAbort.emit()
        except Exception as ex:
            logger.error(f"[bluesky] Error during plan execution: {ex}")
            logger.exception(ex)
            error = ex
            self._recover_stale_run_engine(ex)
            self.sigException.emit(ex)
        else:
            success = True
            self.sigFinish.emit()
        finally:
            self._clear_current_procedure()
            re_state = self._RE.state if self._RE else "idle"
            mapped = _RE_STATE_MAP.get(re_state, EngineState.IDLE)
            self._set_state(mapped)
            # Per-procedure terminal signal so a caller (e.g. ConsoleREProxy)
            # can correlate completion with the exact plan it submitted. error
            # is None on success and on user abort (abort returns normally to
            # the caller, matching the broad-signal behavior).
            self.sigProcedureFinished.emit(item.id, error)
            if on_complete is not None:
                self._invoke_on_complete(on_complete, success)

    def _recover_stale_run_engine(self, ex: BaseException) -> None:
        """Return the RunEngine to "idle" after it raised out of ``RE(plan)``.

        A non-``RunEngineInterrupted`` exception that escapes bluesky's own
        ``_run`` cleanup (e.g. ``sys.stdout.flush()`` when the GUI was launched
        without a console and ``sys.stdout`` is ``None``) skips the final
        ``self._state = "idle"``. The RunEngine then reports "running" forever,
        the engine maps that to ``EngineState.RUNNING`` and every later plan is
        refused. Nothing is executing at this point — ``RE(plan)`` has
        returned — so finish the cleanup bluesky skipped and force "idle".
        """
        run_engine = self._RE
        if run_engine is None or run_engine.state in ("idle", "paused", "panicked"):
            return
        logger.warning(
            "[bluesky] RunEngine still reports '{}' after plan raised {!r}; "
            "resetting it to idle",
            run_engine.state, ex,
        )
        try:
            for plan in list(getattr(run_engine, "_plan_stack", ())):
                try:
                    plan.close()
                except Exception:  # noqa: BLE001
                    pass
            for attr in ("_plan_stack", "_response_stack", "_run_bundlers", "_staged"):
                container = getattr(run_engine, attr, None)
                if container is not None and hasattr(container, "clear"):
                    container.clear()
            run_engine._state = "idle"
        except Exception:  # noqa: BLE001
            logger.exception("[bluesky] Could not reset the RunEngine to idle")

    def _invoke_on_complete(
        self, callback: Callable[[bool], None], success: bool
    ) -> None:
        """Invoke a ``submit(on_complete=...)`` callback on the GUI thread.

        Plans are executed on the engine worker thread, but completion
        callbacks frequently touch Qt widgets (e.g. resuming camera TV mode),
        so the call is marshalled to the main thread. Exceptions in the
        callback are logged and swallowed — a misbehaving callback must not
        take down the engine processor.
        """
        def _run() -> None:
            try:
                callback(success)
            except Exception as ex:
                logger.warning(f"[bluesky] on_complete callback raised: {ex}")

        try:
            invoke_in_main_thread(_run)
        except Exception as ex:
            logger.warning(f"[bluesky] Failed to dispatch on_complete callback: {ex}")

    def _settle_interrupted(self) -> tuple[str, BaseException | None]:
        """Wait on the engine thread until an interrupted plan has settled.

        Returns ``("finished" | "aborted" | "error", error)``. Returns
        immediately with ``"aborted"`` when the RunEngine is not paused (the
        interruption was a stop/abort/halt of a running plan). While paused,
        the control slots (:meth:`_on_resume_finished` and friends) record the
        outcome; a resume that pauses again keeps waiting. If the RunEngine
        leaves "paused" without one of our dispatches in flight (``RE.resume()``
        typed into the console), the outcome is read off the RunEngine state.
        """
        assert self._RE is not None
        if self._RE.state != "paused":
            return "aborted", None

        logger.info("[bluesky] Plan paused; holding the queue until it is resumed or stopped")
        self._announce_pause()
        self._pause_settled.clear()
        self._pause_outcome = None
        self._awaiting_pause = True
        try:
            while True:
                if self._pause_settled.wait(0.25):
                    self._pause_settled.clear()
                    outcome, self._pause_outcome = self._pause_outcome, None
                    if outcome is not None:
                        return outcome
                    continue
                if QThread.currentThread().isInterruptionRequested():
                    return "aborted", None
                if self._control_pending:
                    continue
                state = self._RE.state
                if state == "idle":
                    return "finished", None
                if state == "panicked":
                    return "error", RuntimeError("RunEngine panicked while paused")
        finally:
            self._awaiting_pause = False

    def _announce_pause(self) -> None:
        """Emit sigPause/PAUSED unless pause() already did (plan-initiated
        pauses — ``bps.pause()``, suspenders — never went through pause())."""
        if self._state != EngineState.PAUSED:
            self.sigPause.emit()
            self._set_state(EngineState.PAUSED)

    def _record_pause_outcome(self, outcome: str, error: BaseException | None = None) -> bool:
        """Hand a settled pause to the waiting engine thread.

        Returns False when no plan is waiting (the slot should then signal
        on its own, as it did before pause settlement existed).
        """
        self._control_pending = False
        if not self._awaiting_pause:
            return False
        self._pause_outcome = (outcome, error)
        self._pause_settled.set()
        return True

    # === Control Operations ===

    def pause(self, defer: bool = False) -> None:
        """Pause the currently running plan.

        Args:
            defer: If True, pause at next checkpoint. If False, pause immediately.
        """
        if self._RE is None:
            return

        if self._RE.state != "paused":
            logger.info(f"[bluesky] Pausing plan (defer={defer})")
            self._RE.request_pause(defer)
            self.sigPause.emit()
            self._set_state(EngineState.PAUSED)

    def resume(self) -> None:
        """Resume a paused plan."""
        if self._RE is None or self._RE.state != "paused":
            return

        logger.info("[bluesky] Resuming plan")

        # Run resume in a separate thread to not block
        self._control_pending = True
        self._resume_future = QThreadFuture(
            self._RE.resume,
            key="bluesky_resume",
            name="Bluesky Resume",
            finished_slot=self._on_resume_finished,
            except_slot=self._on_resume_error,
        )
        self._resume_future.start()
        self.sigResume.emit()
        self._set_state(EngineState.RUNNING)

    def _on_resume_finished(self) -> None:
        """Called when the resumed plan ran to completion."""
        if not self._record_pause_outcome("finished"):
            self.sigFinish.emit()
        if self._RE:
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.IDLE))

    def _on_resume_error(self, ex: Exception) -> None:
        """Called when RunEngine.resume() raised.

        bluesky raises RunEngineInterrupted from resume() both when the plan
        pauses again (keep waiting) and when it was stopped/aborted after
        resuming (settle as aborted). Anything else is a plan failure.
        """
        if isinstance(ex, RunEngineInterrupted):
            if self._RE is not None and self._RE.state == "paused":
                logger.info("[bluesky] Plan paused again")
                self._control_pending = False
                self._announce_pause()
                return
            if not self._record_pause_outcome("aborted"):
                self.sigAbort.emit()
        elif not self._record_pause_outcome("error", ex):
            self.sigException.emit(ex)
        if self._RE:
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.ERROR))

    def _interrupt_from_paused(
        self,
        method: Callable[..., Any],
        name: str,
        pending_state: EngineState,
        **kwargs: Any,
    ) -> None:
        """Dispatch a stop/abort/halt on a paused RunEngine off the caller's thread.

        From "paused", bluesky's RunEngine.stop()/abort()/halt() block the
        calling thread until the plan task fully completes cleanup
        (RunEngine._resume_task) — unbounded with real hardware, and every
        caller here is on the GUI thread. Same treatment as resume().
        """
        if self._interrupt_future is not None and self._interrupt_future.isRunning():
            # A second dispatch would make ThreadManager cancel (eventually
            # terminate) the thread hosting the in-flight plan cleanup.
            logger.debug("[bluesky] Interrupt already in flight; not dispatching another")
            return

        self._control_pending = True
        self._interrupt_future = QThreadFuture(
            method,
            key="bluesky_interrupt",
            name=name,
            finished_slot=self._on_interrupt_finished,
            except_slot=self._on_interrupt_error,
            **kwargs,
        )
        self._interrupt_future.start()
        self._set_state(pending_state)

    def _on_interrupt_finished(self) -> None:
        """Called when a stop/abort/halt dispatched from paused completes.

        Settles the paused plan as aborted, which matches what a stop/abort
        of a *running* plan reports (RunEngineInterrupted out of RE(plan)).
        """
        if not self._record_pause_outcome("aborted"):
            self.sigAbort.emit()
        if self._RE:
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.IDLE))

    def _on_interrupt_error(self, ex: Exception) -> None:
        """Called when a stop/abort/halt dispatched from paused fails."""
        if not self._record_pause_outcome("error", ex):
            self.sigException.emit(ex)
        if self._RE:
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.ERROR))

    def stop(self) -> bool:
        """Stop the current plan gracefully (at next checkpoint).

        Bluesky's RunEngine.stop() supports both the running and paused
        states; gating on "running" alone made Stop a silent no-op on a
        paused run. From "paused" the call blocks until plan cleanup
        completes, so it is dispatched off-thread.

        Returns:
            True if a stop was actually dispatched to the RunEngine.
        """
        if self._RE is None:
            return False

        state = self._RE.state
        if state not in ("running", "paused"):
            return False

        logger.info("[bluesky] Stopping plan at next checkpoint")
        if state == "paused":
            self._interrupt_from_paused(
                self._RE.stop, name="Bluesky Stop", pending_state=EngineState.STOPPING
            )
        else:
            self._RE.stop()
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.IDLE))
        return True

    def abort(self, reason: str = "") -> bool:
        """Abort the currently running or paused plan.

        From "paused" the call blocks until plan cleanup completes, so it
        is dispatched off-thread.

        Args:
            reason: Optional reason for the abort.

        Returns:
            True if an abort was actually dispatched to the RunEngine.
        """
        if self._RE is None:
            return False

        state = self._RE.state
        if state not in ("running", "paused"):
            return False

        logger.info(f"[bluesky] Aborting plan: {reason or 'No reason given'}")
        if state == "paused":
            self._interrupt_from_paused(
                self._RE.abort,
                name="Bluesky Abort",
                pending_state=EngineState.ABORTING,
                reason=reason,
            )
        else:
            self._RE.abort(reason=reason)
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.ABORTING))
        # sigAbort is emitted once by _execute_plan when the plan has unwound.
        return True

    def halt(self) -> bool:
        """Halt the current plan immediately (emergency stop).

        From "paused" the call blocks until the plan task unwinds, so it
        is dispatched off-thread.

        Returns:
            True if a halt was actually dispatched to the RunEngine.
        """
        if self._RE is None:
            return False

        state = self._RE.state
        if state not in ("running", "paused"):
            return False

        logger.warning("[bluesky] Halting plan immediately")
        if state == "paused":
            self._interrupt_from_paused(
                self._RE.halt, name="Bluesky Halt", pending_state=EngineState.ABORTING
            )
        else:
            self._RE.halt()
            self._set_state(_RE_STATE_MAP.get(self._RE.state, EngineState.ABORTING))
        # sigAbort is emitted once by _execute_plan when the plan has unwound.
        return True

    # === Bluesky-Specific Methods ===

    def subscribe_kwargs_callable(self, callable_: Callable[[], dict[str, Any]]) -> None:
        """Register a callable that provides metadata for each plan.

        The callable will be invoked before each plan execution, and its
        return value (a dict) will be merged into the plan's kwargs.

        Args:
            callable_: A no-argument function returning a dict of metadata.
        """
        self._kwargs_callables.add(callable_)

    def unsubscribe_kwargs_callable(
        self, callable_: Callable[[], dict[str, Any]]
    ) -> None:
        """Remove a kwargs callable.

        Args:
            callable_: The callable to remove.
        """
        self._kwargs_callables.discard(callable_)

    def _check_if_ready(self, *args: Any) -> None:
        """Check if the queue is empty and RE is idle, emit sigReady if so."""
        if self._RE and self._RE.state == "idle" and self.queue_size == 0:
            self.sigReady.emit()
