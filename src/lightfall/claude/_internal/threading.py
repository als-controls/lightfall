"""Thread-safe utilities for Qt widget access from background threads.

Thin wrapper around lightfall.utils.threads for backward compatibility.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtWidgets import QApplication

from lightfall.utils.provenance import assistant_action
from lightfall.utils.threads import invoke_in_main_thread, is_main_thread

#: How long to wait for interrupted code to unwind before giving up.
_INTERRUPT_GRACE_S = 5.0


def run_on_main_thread(
    func: Callable[..., Any],
    *args: Any,
    timeout: float = 30.0,
    interrupt_on_timeout: bool = False,
    label: str | None = None,
) -> Any:
    """Run a function on the Qt main thread and return its result.

    If already on the main thread, calls directly. Otherwise marshals
    via Qt event and blocks until complete.

    Only assistant tools come through here, so the call runs inside
    ``assistant_action``: a plan it submits is recorded as the assistant's.

    Args:
        func: The function to run.
        *args: Arguments to pass to the function.
        timeout: Seconds to wait for ``func`` to finish.
        interrupt_on_timeout: If ``func`` started but has not finished when
            ``timeout`` expires, raise ``AgentInterrupt`` inside it (see
            :mod:`lightfall.utils.main_thread_interrupt`) instead of leaving
            the main thread blocked. ``func`` is responsible for turning that
            into a result (IPython's ``run_cell`` does); otherwise the
            interrupt surfaces here as a RuntimeError.
        label: Name for ``func`` in logs and interrupt messages.

    Returns:
        The return value of the function.

    Raises:
        RuntimeError: If the function raises an exception or times out.
    """
    app = QApplication.instance()
    if not app or is_main_thread():
        with assistant_action():
            return func(*args)

    from lightfall.utils import main_thread_interrupt as mti

    label = label or getattr(func, "__name__", "agent code")

    # Need to marshal to main thread and block for result
    result_holder: dict[str, Any] = {
        "value": None,
        "error": None,
        "started": threading.Event(),
        "done": threading.Event(),
    }

    def _wrapper() -> None:
        result_holder["started"].set()
        try:
            with assistant_action():
                if interrupt_on_timeout:
                    with mti.armed(label):
                        result_holder["value"] = func(*args)
                else:
                    result_holder["value"] = func(*args)
        except (Exception, mti.AgentInterrupt) as exc:
            # AgentInterrupt must not escape into Qt's event dispatch.
            import traceback
            result_holder["error"] = f"{exc!r}\n{traceback.format_exc()}"
        finally:
            result_holder["done"].set()

    invoke_in_main_thread(_wrapper, force_event=True)

    if not result_holder["done"].wait(timeout=timeout):
        stack = mti.main_thread_stack()
        if not result_holder["started"].is_set():
            # Something else owns the main thread; never interrupt that.
            raise RuntimeError(
                f"Timeout waiting for main thread execution: the main thread was "
                f"busy with other work for {timeout:.0f} s and {label} never started. "
                f"Main thread stack:\n{stack}"
            )
        if not interrupt_on_timeout:
            raise RuntimeError(
                f"Timeout waiting for main thread execution: {label} is still "
                f"running after {timeout:.0f} s. Main thread stack:\n{stack}"
            )
        reason = f"{label} interrupted after {timeout:.0f} s timeout"
        mti.interrupt_main_thread(reason, only_if_armed=True)
        if not result_holder["done"].wait(timeout=_INTERRUPT_GRACE_S):
            raise RuntimeError(
                f"{label} ran past its {timeout:.0f} s timeout and did not stop when "
                f"interrupted (likely blocked in C code); the main thread is still "
                f"blocked. Stack at timeout:\n{stack}"
            )

    if result_holder["error"]:
        raise RuntimeError(result_holder["error"])

    return result_holder["value"]
