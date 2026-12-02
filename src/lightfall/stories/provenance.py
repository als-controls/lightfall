"""While a story runs live, its runs and logbook entries say so (spec §10.3): every start
document gets ``story: {title, file, run_id}`` and every new logbook entry the tag
``story``, so test runs are never mistaken for science."""

from __future__ import annotations

from typing import Any

from lightfall.utils.logging import logger

STORY_TAG = "story"


class Provenance:
    def __init__(self, title: str, file: str, run_id: str) -> None:
        self.md = {"story": {"title": title, "file": file, "run_id": run_id}}
        self._engine: Any = None

    def _kwargs(self) -> dict:
        return dict(self.md)

    def start(self, engine: Any) -> None:
        """Stamp start documents (through *engine*'s kwargs callables) and logbook tags."""
        subscribe = getattr(engine, "subscribe_kwargs_callable", None)
        if callable(subscribe):
            subscribe(self._kwargs)
            self._engine = engine
        else:
            logger.warning("stories: engine {} cannot stamp start documents",
                           type(engine).__name__)
        try:
            from lightfall.logbook.client import LogbookClient

            LogbookClient.get_instance().set_extra_tags([STORY_TAG])
        except Exception:  # noqa: BLE001 - the logbook is optional
            logger.debug("stories: logbook tagging unavailable", exc_info=True)

    def stop(self) -> None:
        """Undo ``start``; safe to call more than once and after a failed start."""
        if self._engine is not None:
            unsubscribe = getattr(self._engine, "unsubscribe_kwargs_callable", None)
            if callable(unsubscribe):
                unsubscribe(self._kwargs)
            self._engine = None
        try:
            from lightfall.logbook.client import LogbookClient

            LogbookClient.get_instance().set_extra_tags(None)
        except Exception:  # noqa: BLE001
            logger.debug("stories: logbook untagging unavailable", exc_info=True)
