"""MCP tools for RunEngine interaction and run data access.

Provides tools for Claude to interact with the NCS RunEngine:
- Get engine status, pause, resume, abort
- Access run history and scan data via Tiled
"""

from __future__ import annotations

import asyncio
from typing import Any

from lightfall.plugins.agents._mcp_helpers import mcp_result
from lightfall.plugins.tool_plugin import ToolPlugin
from lightfall.utils.logging import logger

# Upper bound on lightfall_wait_for_idle.timeout_seconds. Long enough for any
# realistic scan, short enough that a typo can't strand the model for
# the rest of the session.
_WAIT_TIMEOUT_MAX_SECONDS = 3600.0
# Smallest practical poll cadence — prevents busy-spinning if the model
# passes 0 or a negative number. Crossing to the GUI thread on every
# tick is cheap but not free.
_WAIT_POLL_MIN_SECONDS = 0.01
# Grace window below which "engine was idle on first poll" rather than
# "we waited and no run opened" — used by the plan_never_started check.
# 50 ms comfortably exceeds the immediate-return case (single GUI hop +
# loop overhead) without overlapping any realistic polling cadence.
_PLAN_START_GRACE_S = 0.05
# How long to wait before re-asking Tiled for the latest run when the
# uid we observed via the engine's document stream isn't visible yet.
# Tiled occasionally finishes indexing the new run shortly *after* the
# engine flips back to IDLE — without this retry, a successful scan can
# be returned with stale ``last_run`` metadata.
_TILED_INDEX_RETRY_S = 0.5
# Default bound on waiting for Lightfall's Tiled writer to persist the run's
# stop document after the engine reports IDLE.
_TILED_SYNC_TIMEOUT_S = 30.0


# Candidate Tiled sort keys, in preference order (see _recent_runs).
_SORT_KEY_CANDIDATES = ("start.time", "time")

# Once we have PROVEN which sort key a backend honors, we cache it here and
# short-circuit future calls -- a deployment only ever talks to one Tiled
# backend, so the key never changes within a process. ``None`` = not yet
# proven. Reset to None if a cached key ever raises (backend swapped/reconnect).
_verified_sort_key: str | None = None


def _run_start_time(entry: Any) -> float | None:
    """Best-effort start-doc timestamp for a catalog entry, or None."""
    try:
        return (entry.metadata.get("start", {}) or {}).get("time")
    except Exception:
        return None


def _recent_runs(client: Any, limit: int = 1) -> list[Any]:
    """Return the most-recent runs (newest first) with a single bounded request.

    Tiled indexers slice server-side, so this fetches at most ``limit`` entries
    instead of walking the catalog. We ask the server to sort by start time
    descending and take the head; if that isn't available we fall back to the
    tail of the default order (positive offsets, then reversed -- Tiled rejects
    negative slice starts unless ``step == -1``).

    ============================ FOOT-GUN, READ ME ============================
    DO NOT "simplify" this to a single ``client.sort(("time", -1))`` or
    ``client.sort(("start.time", -1))`` call. It looks like dead weight. It is
    not. Both of the following are true and together they are a trap:

      1. The correct sort key DIFFERS BY BACKEND. Modern Tiled (e.g. the 7011
         endstation) sorts on the fully-qualified path ``start.time``; the old
         mongo/databroker adapter on CMS sorts on a bare ``time``. Whichever key
         you hard-code will silently break the other beamline.
      2. Passing a key the backend does NOT recognise does NOT raise. Tiled
         quietly returns the DEFAULT (oldest-first) order. So a ``try/except``
         around ``sort`` cannot detect the failure -- you get the OLDEST run
         back and no error. This is the exact bug that made "Load last run" load
         a stale run. (git log: "Fix Load last run".)

    Therefore we must (a) try each candidate key and ACCEPT a result only if it
    demonstrably reordered the catalog -- put a newer run at the head than the
    default order's head -- and (b) fall back to reversing the default-order
    tail if nothing verifiably sorts. The proven key is then cached in
    ``_verified_sort_key`` so we only pay the detection cost once per process.

    If you are here to change this, add a candidate key -- don't remove the
    verification.
    ===========================================================================

    NEVER iterate ``list(client)`` (returns only the first page, default 100, so
    "the last one" is wrong) or ``client.items()`` (walks every entry -- millions
    on CMS, minutes of network, and it blocks the Qt main thread). Those are the
    greedy patterns this helper exists to replace.
    """
    global _verified_sort_key
    limit = max(1, int(limit))
    try:
        n = len(client)  # single bounded count request
    except Exception:
        n = None
    if n == 0:
        return []

    # Fast path: a previous call already PROVED which key this backend honors.
    # No re-verification needed -- the backend can't change under one process.
    if _verified_sort_key is not None:
        try:
            head = list(client.sort((_verified_sort_key, -1)).values_indexer[:limit])
            if head:
                return head
        except Exception:
            _verified_sort_key = None  # cached key no longer works -> re-detect

    # Head of the default order = the OLDEST run on a time-ascending catalog.
    # Used as a reference to detect whether a server-side sort actually worked.
    default_head_time = None
    if n:
        try:
            first = list(client.values_indexer[:1])
            default_head_time = _run_start_time(first[0]) if first else None
        except Exception:
            default_head_time = None

    for key in _SORT_KEY_CANDIDATES:
        try:
            head = list(client.sort((key, -1)).values_indexer[:limit])
        except Exception:
            continue  # this key/direction not supported -> try the next
        if not head:
            continue
        head_time = _run_start_time(head[0])
        # PROVEN sorted: it verifiably reordered vs the default head. Cache it.
        if (
            default_head_time is not None and head_time is not None
            and head_time > default_head_time
        ):
            _verified_sort_key = key
            return head
        # Can't PROVE it sorted (single run, missing times, unknown count), but
        # can't disprove it either -- accept without caching (stay in detection
        # mode until we get a catalog big enough to verify against).
        if n is None or n <= 1 or default_head_time is None or head_time is None:
            return head
        # else: silent no-op (head is still the oldest) -> try the next key

    # No verifiably-working sort key -> reverse the tail of the default order.
    if not n:
        return []
    try:
        runs = list(client.values_indexer[max(0, n - limit):n])
        runs.reverse()  # default order is time-ascending; newest first
        return runs
    except Exception:
        return []


def _last_run_payload() -> dict[str, Any] | None:
    """Return metadata for the most recent Tiled run, or None if unavailable.

    Designed to be called on the GUI thread (it touches ``TiledService``).
    Errors are swallowed and surfaced as ``None`` — callers embed this in
    larger payloads and shouldn't fail just because Tiled is down.
    """
    try:
        from lightfall.services.tiled_service import TiledService

        service = TiledService.get_instance()
        if not service.is_connected or service._client is None:
            return None

        client = service._client
        runs = _recent_runs(client, 1)
        if not runs:
            return None

        run = runs[0]
        metadata = run.metadata
        start = metadata.get("start", {}) or {}
        stop = metadata.get("stop", {}) or {}
        return {
            # For a bluesky catalog the entry key IS the start-doc uid.
            "uid": start.get("uid"),
            "plan_name": start.get("plan_name", "unknown"),
            "start_time": start.get("time"),
            "stop_time": stop.get("time"),
            "exit_status": stop.get("exit_status", "unknown"),
            "num_points": (stop.get("num_events") or {}).get("primary"),
            "streams": list(run),
        }
    except Exception:
        logger.exception("_last_run_payload failed")
        return None


def _most_recent_uid() -> str | None:
    """Return only the most-recent Tiled key (or None if unavailable).

    Built on top of ``_last_run_payload`` rather than touching Tiled
    directly so test stubs that patch ``_last_run_payload`` automatically
    affect this helper too. Used by ``_wait_for_idle_payload`` to snapshot
    "which run was latest before the wait" so it can distinguish a
    successful empty wait from a plan that failed before opening a run
    document.
    """
    payload = _last_run_payload()
    if not payload:
        return None
    uid = payload.get("uid")
    return uid if isinstance(uid, str) and uid else None


def _abort_plan_payload(reason: str) -> tuple[dict[str, Any], bool]:
    """Build the ``lightfall_abort_plan`` result payload.

    ``engine.abort()`` reports whether an abort was actually dispatched —
    an idle engine has nothing to abort, and claiming success after that
    no-op would mislead the agent into believing hardware was stopped.

    Designed to be called on the GUI thread.

    Returns:
        ``(payload, is_error)`` for ``mcp_result``.
    """
    from lightfall.acquire.engine import get_engine

    engine = get_engine()
    aborted = engine.abort(reason=reason)
    state = engine.state_name
    if not aborted:
        return (
            {
                "success": False,
                "error": f"Nothing to abort: engine state is '{state}'",
                "state": state,
            },
            True,
        )
    return (
        {
            "success": True,
            "message": f"Plan aborted{': ' + reason if reason else ''}",
            "state": state,
        },
        False,
    )


def _read_engine_state_snapshot() -> tuple[str, bool]:
    """Return ``(EngineState.name, is_idle)`` for the current engine.

    Runs on the GUI thread via ``run_on_main_thread``. Failures bubble up
    as a synthetic ``ERROR`` state so the wait loop can report something
    sensible on timeout instead of looping silently on an exception.
    """
    try:
        from lightfall.acquire.engine import get_engine

        engine = get_engine()
        return engine.state.name, engine.is_idle
    except Exception as exc:  # pragma: no cover — defensive
        logger.exception("lightfall_wait_for_idle: engine state read failed: {}", exc)
        return "ERROR", False


def _attach_doc_listener_and_snapshot(
    listener: Any,
) -> tuple[int | None, str, bool]:
    """Subscribe ``listener`` to the engine's document stream AND read the
    current ``(state, is_idle)`` in a single GUI-thread closure.

    Doing both inside one ``run_on_main_thread`` hop is the atomicity
    guarantee we need: between ``engine.subscribe()`` and the state read,
    no Python code (and therefore no document emission) can interleave.
    Without that, a ``start`` document emitted *between* the subscribe and
    the first state read would be missed, and the wait helper would
    misclassify a real run as ``plan_never_started``.

    Returns ``(token, state_name, is_idle)`` on success, or
    ``(None, "ERROR", False)`` if anything failed. ``token=None`` tells the
    caller to skip the matching ``unsubscribe`` step.
    """
    try:
        from lightfall.acquire.engine import get_engine

        engine = get_engine()
        token = engine.subscribe(listener)
        return token, engine.state.name, engine.is_idle
    except Exception:  # pragma: no cover — defensive
        logger.exception("lightfall_wait_for_idle: subscribe+state snapshot failed")
        return None, "ERROR", False


def _detach_doc_listener(token: int) -> None:
    """Remove a subscription installed by ``_attach_doc_listener_and_snapshot``.

    Called from a ``finally`` block in the wait helper so subscribers are
    never leaked even on timeout, cancellation, or unexpected exceptions
    in the polling loop. Errors are logged and swallowed — failing to
    unsubscribe should not turn a successful wait into a tool error.
    """
    try:
        from lightfall.acquire.engine import get_engine

        get_engine().unsubscribe(token)
    except Exception:  # pragma: no cover — defensive
        logger.exception("lightfall_wait_for_idle: unsubscribe failed")


def _tiled_stop_persisted_blocking(uid: str, timeout: float) -> bool:
    """Block (worker thread only) until ``uid``'s stop document is in Tiled.

    Prefers the local ThreadedTiledWriter's signal; only when no writer is
    active does it poll Tiled itself for the stop document. Never raises.
    """
    import time

    try:
        from lightfall.services.tiled_service import TiledService

        service = TiledService.get_instance()
        writer = getattr(service, "_writer", None)
        if writer is not None:
            return bool(writer.wait_until_flushed(uid=uid, timeout=timeout))
        client = getattr(service, "_client", None)
        if client is None or not service.is_connected:
            return False
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                if client[uid].metadata.get("stop"):
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    except Exception:
        logger.exception("lightfall_wait_for_idle: tiled sync wait failed")
        return False


async def _wait_for_idle_payload(
    *,
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 0.5,
    include_last_run: bool = True,
    tiled_sync_timeout_seconds: float = _TILED_SYNC_TIMEOUT_S,
) -> dict[str, Any]:
    """Block until the RunEngine reaches IDLE, the timeout elapses, or cancelled.

    Polls ``engine.is_idle`` on the GUI thread between cooperative
    ``asyncio.sleep`` calls so the SDK event loop stays responsive (cancel
    requests can still land, the worker can still drain).

    The status field distinguishes three success modes:

    - ``"idle"``               — engine reached IDLE; if ``include_last_run``
                                 is true, ``last_run`` is the most recent
                                 Tiled run (which is the one we just waited
                                 for whenever a run document was observed).
    - ``"plan_never_started"`` — engine reached IDLE after a wait but emitted
                                 no ``start`` or ``stop`` documents during
                                 it. This is the real pre-``bps.open_run``
                                 failure case (e.g. ``md`` with a reserved
                                 key of the wrong type). ``last_run`` is
                                 null so the caller cannot accidentally fit
                                 data from a stale prior run.
    - ``"timeout"``             — wait abandoned without reaching IDLE.
    - ``"paused"``              — the plan is paused (operator or pause request);
                                 it will not reach IDLE until resumed or
                                 aborted, so the wait returns at once.

    How we decide whether a run is attributable to this wait:

    We subscribe to the engine's document stream for the duration of the
    wait and record whether we saw any ``start`` (a new run opened) or
    ``stop`` (a run that was already open when we arrived just closed)
    documents. The subscription is the authoritative signal — much more
    reliable than diffing Tiled's most-recent uid, which has a wide-open
    race: a plan submitted shortly before this call can have its ``start``
    indexed by Tiled before we even snapshot, leaving Tiled's "before"
    and "after" uids identical for a perfectly successful run.

    On ``CancelledError`` the exception propagates — callers (the SDK worker)
    drain the response stream on cancel, so we must not block shutdown by
    swallowing it.
    """
    from lightfall.claude._internal.threading import run_on_main_thread

    timeout = max(0.0, min(float(timeout_seconds), _WAIT_TIMEOUT_MAX_SECONDS))
    interval = max(_WAIT_POLL_MIN_SECONDS, float(poll_interval_seconds))

    # Listener state — closure-captured so the engine's emit thread updates
    # these directly. We only read them after unsubscribing, and CPython's
    # GIL guarantees boolean/string assignments are atomic, so no lock.
    saw_start = False
    saw_stop = False
    captured_uid: str | None = None

    def _doc_listener(name: str, doc: Any) -> None:
        nonlocal saw_start, saw_stop, captured_uid
        if name == "start":
            saw_start = True
            if isinstance(doc, dict):
                uid = doc.get("uid")
                if isinstance(uid, str) and uid:
                    captured_uid = uid
        elif name == "stop":
            saw_stop = True
            # Only fall back to stop's `run_start` if we never saw a start
            # ourselves — that means the run was already open before we
            # subscribed (the original bug case). When both are seen, the
            # start uid wins because it represents the most recent run.
            if captured_uid is None and isinstance(doc, dict):
                uid = doc.get("run_start")
                if isinstance(uid, str) and uid:
                    captured_uid = uid

    token, first_state, first_idle = run_on_main_thread(
        lambda: _attach_doc_listener_and_snapshot(_doc_listener)
    )

    loop = asyncio.get_event_loop()
    start = loop.time()
    last_state = first_state
    reached_idle = bool(first_idle)
    # A paused plan stays paused until someone resumes or aborts it, so waiting
    # on would only run out the timeout: report it and let the agent say so.
    paused = (not reached_idle) and first_state == "PAUSED"

    try:
        while not reached_idle and not paused:
            elapsed = loop.time() - start
            if elapsed >= timeout:
                break

            # Cap sleep so we don't overshoot the deadline on the final tick.
            remaining = timeout - elapsed
            await asyncio.sleep(min(interval, remaining))

            state_name, is_idle = run_on_main_thread(_read_engine_state_snapshot)
            last_state = state_name
            if is_idle:
                reached_idle = True
                break
            if state_name == "PAUSED":
                paused = True
                break
    finally:
        if token is not None:
            run_on_main_thread(lambda: _detach_doc_listener(token))

    elapsed = loop.time() - start
    last_run: dict[str, Any] | None = None
    status = "idle" if reached_idle else ("paused" if paused else "timeout")

    # The engine is IDLE, but Lightfall's Tiled writer uploads documents on a
    # background queue and may still be behind. Wait (off the GUI thread, via
    # the default executor) for this run's stop doc to be persisted so the
    # caller doesn't read partial data.
    tiled_synced = False
    if reached_idle and captured_uid:
        sync_timeout = max(0.0, float(tiled_sync_timeout_seconds))
        tiled_synced = await asyncio.get_running_loop().run_in_executor(
            None, _tiled_stop_persisted_blocking, captured_uid, sync_timeout
        )

    if reached_idle and include_last_run:
        # Any document observation means a run is associated with this wait.
        # `saw_start` covers "a new run opened while we watched"; `saw_stop`
        # covers "a run was already open when we subscribed and just closed"
        # — the case that the old Tiled-diff detector misclassified.
        a_run_is_attributable = saw_start or saw_stop
        actually_waited = elapsed > max(interval, _PLAN_START_GRACE_S)

        if a_run_is_attributable:
            last_run = run_on_main_thread(_last_run_payload)
            # Tiled may finish indexing the run shortly after the engine
            # flips IDLE. If the uid we captured from the document stream
            # doesn't yet match Tiled's most-recent, retry once.
            if captured_uid and (
                not last_run or last_run.get("uid") != captured_uid
            ):
                await asyncio.sleep(_TILED_INDEX_RETRY_S)
                last_run = run_on_main_thread(_last_run_payload)
        elif actually_waited:
            # Engine went non-idle and back to idle without emitting any
            # document — a real pre-``bps.open_run`` failure. Don't return
            # a stale last_run; the caller would fit the wrong data.
            status = "plan_never_started"
            last_run = None
        else:
            # First poll was already idle and we never slept. We can't tell
            # "no plan was ever submitted" from "the plan completed before
            # we asked"; return whatever Tiled has as best-effort context.
            last_run = run_on_main_thread(_last_run_payload)

    return {
        "success": True,
        "reached_idle": reached_idle,
        "state": last_state,
        "elapsed_seconds": elapsed,
        "last_run": last_run,
        "status": status,
        "reason": "" if reached_idle else (
            "The plan is paused (by the operator or a pause request) and has not "
            "finished. Do not resume or abort it unless the operator asks; report "
            "where things stand."
            if paused else "timeout"
        ),
        "tiled_synced": bool(tiled_synced),
    }


def _beam_status_payload(force_refresh: bool = False) -> dict[str, Any]:
    """Read the ALS beam status via the polling service.

    Values reflect the service's most recent successful poll. ``force_refresh``
    kicks an immediate background poll; freshly-polled values may not be
    reflected until that poll completes, so the returned snapshot can lag by
    one cycle.
    """
    from lightfall.services.als_beam_status import ALSBeamStatusService

    service = ALSBeamStatusService.get_instance()
    if force_refresh:
        service.force_refresh()
    data = service.get_introspection_data()
    data["success"] = True
    return data


class EngineToolsAgent(ToolPlugin):
    """MCP tools for RunEngine control and run data access."""

    @property
    def name(self) -> str:
        return "engine_tools"

    @property
    def description(self) -> str:
        return "Tools for RunEngine control and run data access"

    @property
    def category(self) -> str:
        return "acquisition"

    def _get_session_manager(self):
        from lightfall.auth.session import SessionManager
        return SessionManager.get_instance()

    def _check_device_control_permission(self) -> tuple[bool, str | None]:
        """Gate for resuming a plan. Pausing and aborting are never gated:
        refusing to stop hardware is the unsafe failure (see auth.engine_guard)."""
        from lightfall.auth.policy import Permission
        session = self._get_session_manager()
        if not session.check_permission(Permission.DEVICE_CONTROL):
            return False, "Permission denied: DEVICE_CONTROL required"
        return True, None

    def create_tools(self) -> list[Any]:
        from lightfall.agents.tooling import tool

        @tool(
            name="lightfall_get_run_status",
            description="Get the current RunEngine status including state, busy flag, and current procedure info.",
            input_schema={"type": "object", "properties": {}},
        )
        async def get_run_status(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            def _get():
                try:
                    from lightfall.acquire.engine import get_engine
                    engine = get_engine()

                    result = {
                        "success": True,
                        "state": engine.state_name,
                        "state_value": engine.state.name,
                    }

                    # Check current procedure
                    proc = engine.get_current_procedure()
                    if proc is not None:
                        result["current_procedure"] = {
                            "name": getattr(proc, "name", None),
                            "priority": getattr(proc, "priority", None),
                        }
                    else:
                        result["current_procedure"] = None

                    # Queue info
                    if hasattr(engine, "_queue"):
                        result["queue_size"] = engine._queue.qsize()

                    return mcp_result(result)
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_get)

        @tool(
            name="lightfall_pause_plan",
            description="Pause the currently running plan. Use defer=true (default) for safe pause at next checkpoint, or defer=false for immediate pause.",
            input_schema={
                "type": "object",
                "properties": {
                    "defer": {
                        "type": "boolean",
                        "description": "If true, pause at next checkpoint (safe). If false, pause immediately.",
                        "default": True,
                    },
                },
            },
        )
        async def pause_plan(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            defer = args.get("defer", True)

            def _pause():
                try:
                    from lightfall.acquire.engine import get_engine
                    engine = get_engine()
                    engine.pause(defer=defer)
                    logger.info("Plan pause requested (defer={})", defer)
                    return mcp_result({
                        "success": True,
                        "message": f"Pause requested (defer={defer})",
                        "state": engine.state_name,
                    })
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_pause)

        @tool(
            name="lightfall_resume_plan",
            description="Resume a paused plan.",
            input_schema={"type": "object", "properties": {}},
        )
        async def resume_plan(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            def _resume():
                has_perm, error = self._check_device_control_permission()
                if not has_perm:
                    return mcp_result({"success": False, "error": error}, is_error=True)

                try:
                    from lightfall.acquire.engine import get_engine
                    engine = get_engine()
                    engine.resume()
                    logger.info("Plan resumed")
                    return mcp_result({
                        "success": True,
                        "message": "Plan resumed",
                        "state": engine.state_name,
                    })
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_resume)

        @tool(
            name="lightfall_abort_plan",
            description="Abort the currently running plan.",
            input_schema={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Optional reason for aborting",
                        "default": "",
                    },
                },
            },
        )
        async def abort_plan(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            reason = args.get("reason", "")

            def _abort():
                try:
                    payload, is_error = _abort_plan_payload(reason)
                    if is_error:
                        logger.info(
                            "Plan abort requested but nothing was aborted: {}",
                            payload.get("error", ""),
                        )
                    else:
                        logger.info("Plan aborted: {}", reason or "(no reason)")
                    return mcp_result(payload, is_error=is_error)
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_abort)

        @tool(
            name="lightfall_get_run_history",
            description="Get recent run history from the Tiled data catalog. Returns UIDs, plan names, start times, and exit status.",
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of runs to return (default: 10)",
                        "default": 10,
                    },
                },
            },
        )
        async def get_run_history(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            limit = args.get("limit", 10)

            def _get():
                try:
                    from lightfall.services.tiled_service import TiledService
                    service = TiledService.get_instance()

                    if not service.is_connected or service._client is None:
                        return mcp_result({
                            "success": False,
                            "error": "Tiled service not connected",
                            "hint": "Check Tiled connection in preferences.",
                        }, is_error=True)

                    client = service._client
                    # Fetch only the newest `limit` runs server-side (bounded).
                    # Do NOT walk the catalog -- see _recent_runs for why.
                    runs = []
                    for run in _recent_runs(client, limit):
                        try:
                            metadata = run.metadata
                            start = metadata.get("start", {}) or {}
                            stop = metadata.get("stop", {}) or {}
                            runs.append({
                                "uid": start.get("uid"),
                                "plan_name": start.get("plan_name", "unknown"),
                                "time": start.get("time"),
                                "exit_status": stop.get("exit_status", "unknown"),
                                "num_points": (stop.get("num_events") or {}).get("primary"),
                            })
                        except Exception as e:
                            runs.append({"error": str(e)})

                    return mcp_result({
                        "success": True,
                        "count": len(runs),
                        "runs": runs,
                    })
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_get)

        @tool(
            name="lightfall_get_scan_data",
            description="Get data from a specific run by UID. Returns column names, shape, and first N rows of the primary data stream.",
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {
                        "type": "string",
                        "description": "Run UID",
                    },
                    "max_rows": {
                        "type": "integer",
                        "description": "Maximum number of rows to return (default: 50)",
                        "default": 50,
                    },
                },
                "required": ["uid"],
            },
        )
        async def get_scan_data(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            uid = args["uid"]
            max_rows = args.get("max_rows", 50)

            def _get():
                from lightfall.services.tiled_service import TiledService
                service = TiledService.get_instance()

                if not service.is_connected or service._client is None:
                    return mcp_result({
                        "success": False,
                        "error": "Tiled service not connected",
                    }, is_error=True)

                client = service._client
                try:
                    run = client[uid]
                except KeyError:
                    return mcp_result({
                        "success": False,
                        "error": f"Run '{uid}' not found",
                    }, is_error=True)

                try:
                    if "primary" not in run:
                        return mcp_result({
                            "success": False,
                            "error": "No 'primary' stream found",
                            "available_streams": list(run),
                            "uid": uid,
                        })

                    from lightfall.utils.tiled_helpers import (
                        read_events,
                        stream_data_keys,
                    )
                    stream = run["primary"]
                    events = read_events(stream)

                    if events is None:
                        return mcp_result({
                            "success": False,
                            "error": "No readable data in primary stream",
                            "stream_keys": list(stream.keys()),
                            "uid": uid,
                        })

                    import numpy as np

                    # data_keys describes each field; it lives either at the top
                    # level (TiledWriter runs) or nested inside the descriptors
                    # (databroker-style/migrated runs). The helper handles both.
                    data_keys = stream_data_keys(stream)
                    # Array-valued fields (detector images, spectra, ...) cannot
                    # be expanded into a JSON table cell, and materializing them
                    # can pull GBs of pixels. Summarize them by shape/dtype
                    # instead — this also fixes the "can only convert an array of
                    # size 1 to a Python scalar" crash from calling .item() on an
                    # image row.
                    array_columns = {
                        name: {
                            "shape": list(dk.get("shape", []) or []),
                            "dtype": dk.get("dtype"),
                        }
                        for name, dk in data_keys.items()
                        if len(dk.get("shape", []) or []) >= 1
                    }

                    # events is an xarray Dataset (or similar mapping).
                    all_cols = list(events.keys())

                    def _is_scalar_col(c: str) -> bool:
                        # Drop timestamp helpers and any array/image field. The
                        # data_keys check catches known arrays; the ndim check is
                        # a lazy (no-download) safety net for anything not in
                        # data_keys.
                        if c.startswith("ts_") or c in array_columns:
                            return False
                        return int(getattr(events[c], "ndim", 1)) <= 1

                    columns = [c for c in all_cols if _is_scalar_col(c)]

                    def _to_scalar(val: Any) -> Any:
                        """JSON-safe scalar; summarize an unexpected array."""
                        arr = np.asarray(val)
                        if arr.ndim == 0:
                            return arr.item()
                        if arr.size == 1:
                            return arr.reshape(-1)[0].item()
                        return {
                            "__array__": True,
                            "shape": list(arr.shape),
                            "dtype": str(arr.dtype),
                        }

                    # Row count without touching array columns: a scalar column
                    # if we have one, else the stop document's num_events.
                    if columns:
                        n_rows = int(np.asarray(events[columns[0]]).shape[0])
                    else:
                        num_events = (run.metadata.get("stop") or {}).get(
                            "num_events", {}
                        ) or {}
                        n_rows = int(num_events.get("primary", 0) or 0)

                    limit = min(n_rows, max_rows)
                    col_arrays = {c: np.asarray(events[c])[:limit] for c in columns}
                    rows = []
                    for i in range(limit):
                        rows.append({c: _to_scalar(col_arrays[c][i]) for c in columns})

                    result = {
                        "success": True,
                        "uid": uid,
                        "columns": columns,
                        "shape": [n_rows, len(columns)],
                        "rows_returned": len(rows),
                        "data": rows,
                    }
                    if array_columns:
                        # Surface image/array fields (name -> shape/dtype) so the
                        # caller knows the run has image data even though it is
                        # not expanded into the table.
                        result["array_columns"] = array_columns
                    return mcp_result(result)
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_get)

        @tool(
            name="lightfall_get_last_run",
            description="Get metadata for the most recent run (shortcut). Returns UID, plan_name, start/stop time, and exit status.",
            input_schema={"type": "object", "properties": {}},
        )
        async def get_last_run(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            def _get():
                try:
                    from lightfall.services.tiled_service import TiledService
                    service = TiledService.get_instance()

                    if not service.is_connected or service._client is None:
                        return mcp_result({
                            "success": False,
                            "error": "Tiled service not connected",
                        }, is_error=True)

                    client = service._client
                    # Fetch ONLY the most-recent run, server-side and bounded
                    # (see _recent_runs -- never walk the catalog here).
                    runs = _recent_runs(client, 1)
                    if not runs:
                        return mcp_result({
                            "success": False,
                            "error": "No runs found in catalog",
                        })

                    run = runs[0]
                    metadata = run.metadata
                    start = metadata.get("start", {}) or {}
                    stop = metadata.get("stop", {}) or {}
                    # For a bluesky catalog the entry key IS the start-doc uid.
                    uid = start.get("uid")

                    return mcp_result({
                        "success": True,
                        "uid": uid,
                        "plan_name": start.get("plan_name", "unknown"),
                        "start_time": start.get("time"),
                        "stop_time": stop.get("time"),
                        "exit_status": stop.get("exit_status", "unknown"),
                        "num_points": (stop.get("num_events") or {}).get("primary"),
                        "streams": list(run),
                    })
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_get)

        @tool(
            name="lightfall_show_run",
            description=(
                "Display a Bluesky run by uid in the Visualization panel. "
                "Opens the panel if it isn't already shown. "
                "Use lightfall_get_last_run or lightfall_get_run_history to find a uid."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {
                        "type": "string",
                        "description": "Run uid (start document uid).",
                    },
                },
                "required": ["uid"],
            },
        )
        async def show_run(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            uid = args.get("uid")
            if not uid:
                return mcp_result(
                    {"success": False, "error": "uid is required"},
                    is_error=True,
                )

            def _show():
                try:
                    from lightfall.core.services import ServiceRegistry
                    from lightfall.services.tiled_service import TiledService
                    from lightfall.ui.docking import DockingManager
                    from lightfall.ui.panels.visualization_panel import VisualizationPanel

                    service = TiledService.get_instance()
                    if not service.is_connected or service._client is None:
                        return mcp_result(
                            {"success": False, "error": "Tiled service not connected"},
                            is_error=True,
                        )
                    try:
                        entry = service._client[uid]
                    except KeyError:
                        return mcp_result(
                            {"success": False, "error": f"Run uid {uid!r} not found"},
                            is_error=True,
                        )

                    dm = ServiceRegistry.get_instance().get(DockingManager, None)
                    if dm is None:
                        return mcp_result(
                            {"success": False, "error": "DockingManager not available"},
                            is_error=True,
                        )

                    viz_panel_id = "lightfall.panels.visualization"
                    dm.show_panel(viz_panel_id)
                    panel = dm.get_panel(viz_panel_id)
                    if not isinstance(panel, VisualizationPanel):
                        return mcp_result(
                            {"success": False, "error": "Visualization panel unavailable"},
                            is_error=True,
                        )

                    panel.open_run(entry)
                    return mcp_result({"success": True, "uid": uid})
                except Exception as e:
                    logger.exception("lightfall_show_run failed")
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_show)

        @tool(
            name="lightfall_wait_for_idle",
            description=(
                "Block until the RunEngine returns to IDLE, then return its state, "
                "an outcome `status`, and (optionally) the most recent run's "
                "metadata. Use this to wait for a scan to finish before fitting "
                "data or running follow-up plans. This suspends the model inside "
                "the tool call until the engine is idle, so prefer it over polling "
                "lightfall_get_run_status in a loop, and over any scheduled or "
                "timed wakeup, which may not fire in Lightfall's embedded session.\n"
                "\n"
                "status values:\n"
                "  - 'idle'               : engine reached IDLE; `last_run` is the\n"
                "                           run that just finished (when one was\n"
                "                           attributable to this wait — detected via\n"
                "                           the engine's document stream, not by\n"
                "                           diffing Tiled's most-recent uid).\n"
                "  - 'plan_never_started' : engine returned to IDLE after a wait but\n"
                "                           emitted no start/stop documents — the\n"
                "                           submitted plan failed before bps.open_run.\n"
                "                           `last_run` is null (a stale prior run is\n"
                "                           intentionally suppressed). Inspect engine\n"
                "                           logs; do NOT fit any data.\n"
                "  - 'timeout'            : abandoned without reaching IDLE.\n"
                "  - 'paused'             : the plan is paused (by the operator or a\n"
                "                           pause request) and has not finished. Do not\n"
                "                           resume or abort it unless the operator asks;\n"
                "                           report where things stand.\n"
                "\n"
                "`tiled_synced` (bool): after IDLE, the tool also waits (up to\n"
                "`tiled_sync_timeout_seconds`, default 30) for Lightfall's Tiled writer\n"
                "to persist the run's stop document. True = the run is fully in Tiled;\n"
                "false = timed out, no attributable run, or no Tiled writer/connection\n"
                "(data may be partial; re-check before fitting).\n"
                "\n"
                "Defaults: timeout_seconds=600 (max 3600), poll_interval=0.5s."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "timeout_seconds": {
                        "type": "number",
                        "description": "Abandon and return reason='timeout' if the engine isn't idle by then. Clamped to [0, 3600].",
                        "default": 600.0,
                    },
                    "poll_interval_seconds": {
                        "type": "number",
                        "description": "How often to re-check engine state. Clamped to a minimum of 0.01s.",
                        "default": 0.5,
                    },
                    "tiled_sync_timeout_seconds": {
                        "type": "number",
                        "description": "After IDLE, max seconds to wait for the run's documents to be persisted to Tiled (sets tiled_synced).",
                        "default": 30.0,
                    },
                    "include_last_run": {
                        "type": "boolean",
                        "description": "When idle, include the most recent run's metadata (uid, plan_name, exit_status, …) so you don't need a second lightfall_get_last_run call.",
                        "default": True,
                    },
                },
            },
        )
        async def wait_for_idle(args: dict) -> dict[str, Any]:
            timeout_seconds = float(args.get("timeout_seconds", 600.0))
            poll_interval_seconds = float(args.get("poll_interval_seconds", 0.5))
            include_last_run = bool(args.get("include_last_run", True))
            tiled_sync_timeout_seconds = float(
                args.get("tiled_sync_timeout_seconds", _TILED_SYNC_TIMEOUT_S)
            )

            try:
                payload = await _wait_for_idle_payload(
                    timeout_seconds=timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    include_last_run=include_last_run,
                    tiled_sync_timeout_seconds=tiled_sync_timeout_seconds,
                )
                return mcp_result(payload)
            except asyncio.CancelledError:
                # Propagate cleanly — the SDK worker drains the response
                # stream on cancel, and we must not block shutdown.
                raise
            except Exception as e:
                logger.exception("lightfall_wait_for_idle failed")
                return mcp_result({"success": False, "error": str(e)}, is_error=True)

        @tool(
            name="lightfall_get_beam_status",
            description=(
                "Get ALS storage-ring beam status: ring current (mA), beam/shutter "
                "availability, energy (GeV), lifetime (hours), beam-position stability, "
                "and the operations comment. Values reflect the most recent completed poll "
                "(the service polls about every 60 s). Use this to explain why a beamline "
                "diode reads no beam (ring dump vs shutter closed vs mis-steering). "
                "force_refresh=true schedules an immediate background poll, but its results "
                "appear on a SUBSEQUENT call, not this one."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "force_refresh": {
                        "type": "boolean",
                        "description": "Schedule an immediate background poll. Its result appears on a later call, not this one.",
                        "default": False,
                    },
                },
            },
        )
        async def get_beam_status(args: dict) -> dict[str, Any]:
            from lightfall.claude._internal.threading import run_on_main_thread

            force = args.get("force_refresh", False)

            def _get():
                try:
                    return mcp_result(_beam_status_payload(force_refresh=force))
                except Exception as e:
                    return mcp_result({"success": False, "error": str(e)}, is_error=True)

            return run_on_main_thread(_get)

        return [
            get_run_status,
            pause_plan,
            resume_plan,
            abort_plan,
            get_run_history,
            get_scan_data,
            get_last_run,
            show_run,
            get_beam_status,
            wait_for_idle,
        ]
