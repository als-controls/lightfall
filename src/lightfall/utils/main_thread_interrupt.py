"""Interrupt code that is blocking the Qt main thread.

Agent tools (notably ``lightfall_ipython_execute``) run code on the main
thread. When that code blocks forever -- ``status.wait()`` with no timeout,
an ophyd ``stage()`` whose readback never matches, a polling loop -- the
whole application freezes and only a restart used to clear it.

This module raises :class:`AgentInterrupt` in the main thread, the same way
Ctrl-C raises ``KeyboardInterrupt`` in a terminal script:

- POSIX: ``SIGUSR2`` is sent to the main thread with ``pthread_kill``. Python
  wakes blocking waits (``Event.wait``, lock acquires, ``time.sleep``) on a
  signal, runs the handler, and the handler's exception aborts the wait.
  ``kill -USR2 <pid>`` from a shell does the same thing (always raises).
- Windows: ``PyThreadState_SetAsyncExc``. This only fires when the main
  thread next runs Python bytecode, so it breaks busy loops but not a
  blocked wait.

Neither mechanism can break C code that blocks while holding the GIL.

Agent code is "armed" while it runs (:func:`armed`). Requests made with
``only_if_armed=True`` -- the automatic timeout path -- are ignored by the
handler unless agent code is still running when the signal lands, so a late
interrupt never hits unrelated work.
"""

from __future__ import annotations

import contextlib
import ctypes
import signal
import sys
import threading
import traceback
from collections.abc import Iterator

from lightfall.utils.logging import logger

_SIGNAL = getattr(signal, "SIGUSR2", None)

_lock = threading.Lock()
_armed_label: str | None = None  # label of the agent code running, if any
_pending: tuple[str, bool] | None = None  # (reason, only_if_armed)
_installed = False


class AgentInterrupt(KeyboardInterrupt):
    """Raised in the main thread to break a blocking call.

    A ``KeyboardInterrupt`` subclass so ``except Exception:`` blocks in the
    interrupted code do not swallow it.
    """


def install() -> bool:
    """Install the ``SIGUSR2`` handler. Must run on the main thread.

    Idempotent. Returns True if the signal path is available (POSIX).
    """
    global _installed
    if _installed:
        return _SIGNAL is not None
    if _SIGNAL is None or not hasattr(signal, "pthread_kill"):
        _installed = True
        return False
    try:
        signal.signal(_SIGNAL, _handler)
    except ValueError:  # not on the main thread (e.g. a test worker)
        return False
    _installed = True
    return True


def _handler(signum, frame) -> None:  # noqa: ARG001 - signal API
    global _pending
    with _lock:
        pending, _pending = _pending, None
        label = _armed_label
    reason, only_if_armed = pending or ("SIGUSR2 received", False)
    if only_if_armed and label is None:
        logger.info("Main-thread interrupt dropped: the agent code had already finished")
        return
    logger.warning("Interrupting main thread: {}", reason)
    raise AgentInterrupt(reason)


@contextlib.contextmanager
def armed(label: str) -> Iterator[None]:
    """Mark agent code as running on the main thread for the duration."""
    global _armed_label
    with _lock:
        _armed_label = label
    try:
        yield
    finally:
        with _lock:
            _armed_label = None


def armed_label() -> str | None:
    """Label of the agent code currently running on the main thread, if any."""
    with _lock:
        return _armed_label


def interrupt_main_thread(reason: str, *, only_if_armed: bool = True) -> bool:
    """Raise :class:`AgentInterrupt` in the main thread.

    Args:
        reason: Message carried by the exception (and logged).
        only_if_armed: If True, do nothing unless agent code is running, and
            have the handler re-check that when the signal lands.

    Returns:
        True if an interrupt was sent.
    """
    global _pending
    main = threading.main_thread()
    if threading.current_thread() is main:
        raise RuntimeError("interrupt_main_thread must be called from another thread")
    with _lock:
        if only_if_armed and _armed_label is None:
            return False
        _pending = (reason, only_if_armed)

    if _installed and _SIGNAL is not None:
        signal.pthread_kill(main.ident, _SIGNAL)
        return True

    # Fallback (Windows, or handler not installed): async exception. Only
    # delivered when the main thread next executes bytecode.
    with _lock:
        _pending = None
    n = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(main.ident), ctypes.py_object(AgentInterrupt)
    )
    return n == 1


def main_thread_stack(limit: int = 25) -> str:
    """Formatted stack of the main thread, innermost call last."""
    frame = sys._current_frames().get(threading.main_thread().ident)
    if frame is None:
        return "<main thread stack unavailable>"
    return "".join(traceback.format_stack(frame, limit=limit))
