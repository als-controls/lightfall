"""A story run in the user's running Lightfall (spec §8, §10).

``LiveStoryRun`` is a state machine on the GUI thread. Each stage starts when the previous
one signals; nothing here pumps the event loop:

    prepare -> act -> settle -> check -> verify -> finish  (-> restore -> prepare ...)

The session's own sign-in, permissions and device backend apply; the story's ``sim:``
fields do not. ``abort()`` from any stage stops the agent and the engine and still writes
the report."""

from __future__ import annotations

import dataclasses
import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from lightfall.utils.logging import logger

STAGES = ("prepare", "act", "settle", "check", "verify", "finish", "restore")

_ACTIVE: LiveStoryRun | None = None


def active_run() -> LiveStoryRun | None:
    """The live story run in progress, if any (one at a time per app)."""
    return _ACTIVE


class LiveStoryRun(QObject):
    stage_changed = Signal(str)
    #: The new run's Trace, at the start of each repeat (viewers attach to it).
    trace_started = Signal(object)
    run_finished = Signal(dict)
    all_finished = Signal(dict)

    SETTLE_TIMEOUT_S = 120.0

    def __init__(self, story_path: str | Path, *, repeat: int | None = None,
                 checkpoint: bool = True, inject: bool = False,
                 results_root: Path | None = None, host: Any = None) -> None:
        super().__init__()
        from lightfall.stories.model import load_story
        from lightfall.stories.runner import RESULTS_ROOT, _slug

        self.story_path = Path(story_path).resolve()
        self.story = load_story(self.story_path)
        self.repeat = repeat or self.story.repeat
        self.checkpoint_enabled = checkpoint
        self.inject = inject
        self.root = (results_root or RESULTS_ROOT) / (
            f"{datetime.now():%Y-%m-%dT%H%M%S}-live-"
            f"{_slug(self.story_path.stem.replace('.story', ''))}")
        self.results: list[dict] = []
        self.stage = "idle"
        self.aborted = False
        self.checkpoint: Any = None
        self._host = host
        self._conv: Any = None
        self._finalize: Any = None
        self._run: dict[str, Any] = {}
        self._settle_timer: QTimer | None = None

    # --- control -----------------------------------------------------------------------
    def start(self) -> None:
        global _ACTIVE
        if _ACTIVE is not None:
            raise RuntimeError("a story is already running")
        _ACTIVE = self
        self.root.mkdir(parents=True, exist_ok=True)
        if self.checkpoint_enabled:
            self._take_checkpoint()
        self._prepare()

    def abort(self, reason: str = "aborted by the user") -> None:
        """Stop the agent and the engine now; the run finishes as 'aborted'."""
        if self.aborted or self.stage in ("idle", "done"):
            return
        self.aborted = True
        self._run["aborted"] = reason
        logger.warning("story aborted: {}", reason)
        try:
            from lightfall.acquire.engine import peek_engine

            engine = peek_engine()
            if engine is not None and not engine.is_idle:
                engine.abort("story aborted")
        except Exception:  # noqa: BLE001 - stopping must not raise
            logger.exception("stories: engine abort failed")
        if self._conv is not None and not self._conv.done:
            self._conv.cancel("aborted")  # its finished signal moves us on
        elif self.stage in ("settle", "check", "restore"):
            self._finish()

    # --- stages ------------------------------------------------------------------------
    def _set_stage(self, stage: str) -> None:
        self.stage = stage
        self.stage_changed.emit(stage)

    @property
    def host(self) -> Any:
        if self._host is None:
            from lightfall.stories.host import LiveHost

            self._host = LiveHost()
        return self._host

    def _prepare(self) -> None:
        from lightfall.stories.host import catalog_of
        from lightfall.stories.model import story_hash
        from lightfall.stories.provenance import Provenance
        from lightfall.stories.runner import _story_id, lightfall_version
        from lightfall.stories.trace import StatePoller, Trace, attach_engine

        self._set_stage("prepare")
        i = len(self.results) + 1
        self.run_dir = self.root / f"run-{i:02d}"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        s = self.story
        self._run = {"story": s.title, "file": str(self.story_path),
                     "hash": story_hash(self.story_path), "seed": None, "live": True,
                     "story_id": _story_id(self.story_path),
                     "host": self.host.label, "role": "session",
                     "started": datetime.now().isoformat(), "inject": self.inject,
                     "lightfall": lightfall_version(), "ignored_sim": _ignored_sim(s)}
        self._t0 = time.monotonic()
        self.trace = Trace(self.run_dir / "trace.jsonl")
        self.trace_started.emit(self.trace)
        self._detach_engine = attach_engine(self.trace)
        start_recording = getattr(self.host, "start_recording", None)
        if callable(start_recording):
            start_recording()
        self.poller = StatePoller(self.trace, catalog_of(self.host))
        self.provenance = Provenance(s.title, str(self.story_path), uuid.uuid4().hex[:12])
        self.provenance.start(self.host.engine())
        self._act()

    def _act(self) -> None:
        from lightfall.stories.agents import prepare_actor, prepare_injected

        self._set_stage("act")
        if self.aborted:
            self._finish()
            return
        try:
            if self.inject:
                self._conv, self._finalize = prepare_injected(self.story, self.host, self.trace)
            else:
                self._conv, self._finalize = prepare_actor(self.story, self.host, self.trace)
        except Exception as e:  # noqa: BLE001 - a harness fault is an outcome
            self._error(e)
            return
        self._conv.finished.connect(self._on_acted)
        self._conv.start()

    def _on_acted(self, _result: Any) -> None:
        out = self._finalize()
        self._conv = None
        if self.inject:
            self._run["assistant"] = {"text": out.final_text, "metrics": out.metrics(),
                                      "agent": out.resolved, "errors": out.errors}
            self._run["not_applicable"] = None
        else:
            self._run["actor"] = {"text": out.drive.final_text, "steps": out.steps,
                                  "friction": out.friction, "metrics": out.drive.metrics(),
                                  "agent": out.drive.resolved, "errors": out.drive.errors}
            self._run["not_applicable"] = out.not_applicable
        if self.aborted:
            self._finish()
        else:
            self._settle()

    def _settle(self) -> None:
        self._set_stage("settle")
        deadline = time.monotonic() + self.SETTLE_TIMEOUT_S
        quiet = {"since": None}

        def tick() -> None:
            if self.aborted:
                self._stop_settle()
                self._finish()
                return
            from lightfall.acquire.engine import peek_engine

            engine = peek_engine()
            idle = engine is None or (engine.is_idle and not getattr(engine, "queue_size", 0))
            now = time.monotonic()
            if idle:
                quiet["since"] = quiet["since"] or now
            else:
                quiet["since"] = None
            if (quiet["since"] and now - quiet["since"] >= 1.0) or now >= deadline:
                self._stop_settle()
                self._check()

        self._settle_timer = QTimer(self)
        self._settle_timer.setInterval(250)
        self._settle_timer.timeout.connect(tick)
        self._settle_timer.start()

    def _stop_settle(self) -> None:
        if self._settle_timer is not None:
            self._settle_timer.stop()
            self._settle_timer = None

    def _check(self) -> None:
        from lightfall.stories.checks import evaluate

        self._set_stage("check")
        self.final = self.poller.stop()
        self._run["checks"] = [
            dataclasses.asdict(evaluate(c, self.trace.events, self.final, self.host.env,
                                        sim=self.host.is_sim))
            for c in self.story.checks]
        self._verify()

    def _verify(self) -> None:
        from lightfall.stories.agents import prepare_verifier

        self._set_stage("verify")
        if self.aborted or self._run.get("not_applicable"):
            self._run["verdicts"] = []
            self._finish()
            return
        try:
            self._conv, self._finalize = prepare_verifier(self.story, self.host, self.trace)
        except Exception as e:  # noqa: BLE001
            self._error(e)
            return
        if self._conv is None:
            self._run["verdicts"] = []
            self._finish()
            return
        self._conv.finished.connect(self._on_verified)
        self._conv.start()

    def _on_verified(self, _result: Any) -> None:
        verdicts, ver = self._finalize()
        self._conv = None
        self._run["verdicts"] = [dataclasses.asdict(v) for v in verdicts]
        if ver is not None:
            self._run["verifier"] = {"metrics": ver.metrics(), "agent": ver.resolved,
                                     "errors": ver.errors}
        self._finish()

    def _error(self, e: Exception) -> None:
        import traceback

        logger.exception("live story run failed")
        self._run["outcome"] = "error"
        self._run["error"] = f"{type(e).__name__}: {e}"
        self._run["traceback"] = traceback.format_exc()[-4000:]
        self._conv = None
        self._finish()

    def _finish(self) -> None:
        from lightfall.stories.runner import _moved, outcome

        if self.stage == "finish":
            return
        self._set_stage("finish")
        self._stop_settle()
        try:
            if getattr(self, "poller", None) is not None and "checks" not in self._run:
                self.final = self.poller.stop()
            self._save_screenshot()
            self._run["moved"] = _moved(self.trace)
            self._run["runs"] = [{"uid": e.get("uid"), "plan": e.get("plan")}
                                 for e in self.trace.query(kind="run_start", limit=10_000)]
        finally:
            self._teardown_run()
        if "outcome" not in self._run:
            self._run["outcome"] = outcome(self._run)
        self._run["wall_s"] = round(time.monotonic() - self._t0, 1)
        (self.run_dir / "result.json").write_text(
            json.dumps(self._run, indent=1, default=str), encoding="utf-8")
        self.results.append(self._run)
        self.run_finished.emit(self._run)
        if not self.aborted and len(self.results) < self.repeat:
            self._restore_then_next()
        else:
            self._all_done()

    def _teardown_run(self) -> None:
        for step in (lambda: self.provenance.stop(),
                     lambda: self._detach_engine(),
                     lambda: getattr(self.host, "stop_recording", lambda: None)(),
                     lambda: self.trace.close()):
            try:
                step()
            except Exception:  # noqa: BLE001 - teardown always completes
                logger.debug("stories: teardown step failed", exc_info=True)

    def _save_screenshot(self) -> None:
        import base64

        from lightfall.claude.tools.screenshot import capture_screenshot_b64

        try:
            data = capture_screenshot_b64(self.host.window)
            if data:
                (self.run_dir / "screenshots").mkdir(exist_ok=True)
                (self.run_dir / "screenshots" / "final.png").write_bytes(base64.b64decode(data))
        except Exception:  # noqa: BLE001
            logger.debug("story: final screenshot failed", exc_info=True)

    # --- checkpoint --------------------------------------------------------------------
    def _take_checkpoint(self) -> None:
        try:
            from lightfall.acquire.checkpoints import CheckpointStore

            self.checkpoint = CheckpointStore.get_instance().capture(
                f"story: {self.story.title}", source="story")
        except Exception:  # noqa: BLE001
            logger.exception("stories: checkpoint failed; the run goes on without one")
            self.checkpoint = None

    def changed_since_checkpoint(self) -> list[dict]:
        if self.checkpoint is None:
            return []
        from lightfall.acquire.checkpoints import compare

        return [r for r in compare(self.checkpoint) if r["changed"]]

    def restore_checkpoint(self) -> str | None:
        """Queue the restore plan (through the engine guard: the user's own permission)."""
        if self.checkpoint is None:
            return None
        from lightfall.plugins.agents.checkpoint_tools import submit_restore

        proc_id, _targets = submit_restore(self.checkpoint, None,
                                           f"restore after story '{self.story.title}'")
        return proc_id

    def _restore_then_next(self) -> None:
        self._set_stage("restore")
        try:
            self.restore_checkpoint()
        except Exception:  # noqa: BLE001
            logger.exception("stories: restore between repeats failed")
        deadline = time.monotonic() + self.SETTLE_TIMEOUT_S
        timer = QTimer(self)
        timer.setInterval(250)

        def tick() -> None:
            from lightfall.acquire.engine import peek_engine

            engine = peek_engine()
            idle = engine is None or (engine.is_idle and not getattr(engine, "queue_size", 0))
            if self.aborted or idle or time.monotonic() >= deadline:
                timer.stop()
                if self.aborted:
                    self._all_done()
                else:
                    self._prepare()

        timer.timeout.connect(tick)
        QTimer.singleShot(500, timer.start)  # let the restore plan get queued

    def _all_done(self) -> None:
        global _ACTIVE
        from lightfall.stories.report import write_report

        summary = write_report(self.root, self.story, self.story_path, self.results)
        self.stage = "done"
        _ACTIVE = None
        self.stage_changed.emit("done")
        self.all_finished.emit({"dir": str(self.root), **summary})


def _ignored_sim(story) -> list[str]:
    """The story's ``sim:`` fields that a live run does not apply."""
    out = []
    if story.sim.seed:
        out.append(f"sim.seed ({story.sim.seed})")
    if story.sim.set:
        out.append("sim.set (" + ", ".join(f"{k}={v}" for k, v in story.sim.set.items()) + ")")
    if story.sim.role != "user":
        out.append(f"sim.role ({story.sim.role})")
    if story.sim.faults:
        out.append("sim.faults (" + ", ".join(f.label() for f in story.sim.faults) + ")")
    if story.sim.logbook:
        out.append(f"sim.logbook ({len(story.sim.logbook)} entries)")
    if getattr(story, "approvals", "none") != "none":
        out.append(f"approvals ({story.approvals}; the session's own prompts apply)")
    return out
