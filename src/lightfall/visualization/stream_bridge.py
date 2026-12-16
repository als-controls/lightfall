# src/lightfall/visualization/stream_bridge.py
"""Bridges a Tiled streaming subscription to the Qt GUI thread.

The Tiled subscription callback fires on a background daemon thread; this
QObject re-emits each update as a Qt signal so GUI-thread slots can update
widgets safely. Only emit here — never touch widgets on the callback thread.
"""
from __future__ import annotations

from typing import Any

from loguru import logger
from PySide6.QtCore import QObject, Signal

from lightfall.services.tiled_subscription import start_subscription

# Largest websocket message the subscription accepts. Tiled pushes every array
# append with its data inline (``array-data`` with ``payload``), so one
# 2048x2048 uint16 frame is ~8 MB. Tiled's default (1 MB) makes websockets
# close with 1009 on the first frame and the subscription then disconnects
# permanently ("Message exceeds max_size ... disconnect permanently"), so live
# image views stop updating. 256 MiB covers a 4096x4096 float64 frame.
STREAM_MAX_MESSAGE_BYTES = 256 * 1024 * 1024


class StreamBridge(QObject):
    update_received = Signal(object)  # emitted on the GUI thread (queued)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._sub: Any | None = None

    def connect_node(self, node: Any) -> None:
        """Subscribe to a Tiled node's stream; emit update_received per push."""
        self.disconnect()
        # Subscription API per Task 1's recorded form (container-level if available,
        # else per-child). The prior spike proved: sub = node.subscribe();
        # sub.new_data.add_callback(cb); sub.start_in_thread(start=1).
        sub = node.subscribe()
        sub_new_data = getattr(sub, "new_data", None)
        if sub_new_data is not None:           # tiled ArraySubscription style
            sub_new_data.add_callback(self._on_update)
        else:                                   # _FakeSub / alt style
            sub.add_callback(self._on_update)
        # Raises SubscriptionStartError instead of hanging when the server
        # rejects the handshake (issue #80); the panel logs it and stays unsubscribed.
        start_subscription(sub, start=1, max_size=STREAM_MAX_MESSAGE_BYTES)
        self._sub = sub

    def _on_update(self, update: Any) -> None:
        # BACKGROUND THREAD. Do not touch widgets. Signal is queued to GUI thread.
        self.update_received.emit(update)

    def disconnect(self) -> None:
        if self._sub is not None:
            try:
                self._sub.disconnect()
            except Exception as e:
                logger.warning("StreamBridge disconnect error: {}", e)
            self._sub = None
