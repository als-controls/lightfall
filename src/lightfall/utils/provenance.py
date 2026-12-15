"""Who asked for an action: the operator, or an assistant acting through a tool.

Assistant tools reach the application through ``run_on_main_thread``, which
wraps the call in :func:`assistant_action`. Code that wants to record who
started something (the engine, for a submitted plan) reads
:func:`current_submitter` at that moment.
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

OPERATOR = "operator"
ASSISTANT = "assistant"

_local = threading.local()


@contextmanager
def assistant_action() -> Iterator[None]:
    """Mark everything done on this thread inside the block as the assistant's."""
    _local.depth = getattr(_local, "depth", 0) + 1
    try:
        yield
    finally:
        _local.depth -= 1


def current_submitter() -> str:
    """``ASSISTANT`` inside an :func:`assistant_action` block, else ``OPERATOR``."""
    return ASSISTANT if getattr(_local, "depth", 0) > 0 else OPERATOR
