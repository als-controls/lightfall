"""Bookkeeping for tool calls queued to the Qt main thread.

An agent's tools often marshal work to the GUI thread and block until it is
done (``run_on_main_thread``). If the GUI thread is itself blocked waiting for
that agent's worker to stop, neither can proceed. Each queued call records
the worker that made it (its *owner*), so stopping that worker can cancel the
calls that have not started yet:

- a call that has **not started** is cancelled atomically: its caller gets a
  definite "not run" error and the queued event does nothing when delivered;
- a call that **has started** is never interrupted here; it finishes and its
  caller gets its real result.

So a hardware action is never run after its caller was told it was not, and
never reported as not done when it was.
"""
from __future__ import annotations

import threading
from contextvars import ContextVar
from typing import Any

_owner: ContextVar[Any] = ContextVar("lightfall_main_thread_call_owner", default=None)

_lock = threading.Lock()
_pending: set[MainThreadCall] = set()


def set_call_owner(owner: Any) -> None:
    """Mark calls made from the current context (and tasks/threads it starts) as ``owner``'s."""
    _owner.set(owner)


class MainThreadCall:
    """One queued call. ``claim()`` (main thread) and ``cancel()`` race safely."""

    PENDING, RUNNING, CANCELLED = "pending", "running", "cancelled"

    def __init__(self) -> None:
        self.owner = _owner.get()
        self.state = self.PENDING
        self._state_lock = threading.Lock()
        with _lock:
            _pending.add(self)

    def claim(self) -> bool:
        """Main thread, before running: True if the call may run."""
        with self._state_lock:
            if self.state != self.PENDING:
                return False
            self.state = self.RUNNING
            return True

    def cancel(self) -> bool:
        """Any thread: True if the call had not started and now never will."""
        with self._state_lock:
            if self.state != self.PENDING:
                return False
            self.state = self.CANCELLED
        self.forget()
        return True

    def forget(self) -> None:
        with _lock:
            _pending.discard(self)


def pending_count(owner: Any) -> int:
    """How many of ``owner``'s calls are queued and not yet started."""
    with _lock:
        return sum(1 for c in _pending if c.owner is owner and c.state == c.PENDING)


def cancel_pending_calls(owner: Any, reason: str) -> int:
    """Cancel ``owner``'s calls that have not started; returns how many.

    Each cancelled caller is woken with an error that says the call was not
    run and why (see ``run_on_main_thread``).
    """
    if owner is None:
        return 0
    with _lock:
        mine = [c for c in _pending if c.owner is owner]
    count = 0
    for call in mine:
        if call.cancel():
            notify = getattr(call, "on_cancel", None)
            if notify is not None:
                notify(reason)
            count += 1
    return count
