"""Run a story: one SimApp per repeat, each in its own process; one report for all.

``run_once`` executes in a child process (``python -m lightfall.stories _run-one``): it
boots the sim app, plays the story, checks, verifies, and writes ``result.json`` and the
trace into its run folder. ``run_story`` (the parent) starts the children, waits, and
writes ``report.md`` and ``result.json`` for the whole run.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from lightfall.utils.logging import logger

RESULTS_ROOT = Path.home() / "lightfall" / "stories" / "results"


@dataclasses.dataclass
class RunOptions:
    inject: bool = False
    actor: str | None = None
    verifier: str | None = None
    assistant: str | None = None
    assistant_model: str | None = None


def lightfall_version() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        import lightfall

        out["version"] = getattr(lightfall, "__version__", "")
        root = Path(lightfall.__file__).resolve().parents[2]
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, timeout=10)
        if commit.returncode == 0:
            out["commit"] = commit.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return out


def _apply_sim_set(sim, positions: dict[str, float]) -> None:
    if not positions:
        return
    import bluesky.plan_stubs as bps

    args: list[Any] = []
    for name, value in positions.items():
        dev = sim.env.devices.get(name)
        if dev is None:
            raise ValueError(f"sim.set: no device '{name}'")
        args += [dev, value]
    sim.env.run_plan(bps.mv(*args), "story setup")


def _settle(sim, timeout_s: float = 120.0) -> None:
    from lightfall.acquire.engine import peek_engine

    def idle() -> bool:
        engine = peek_engine()
        return engine is None or (engine.is_idle and not getattr(engine, "queue_size", 0))

    sim.pump(idle, timeout_s)
    sim.pump(lambda: False, 1.0)  # let the Tiled writer flush


def run_once(story_path: Path, seed: str | None, run_dir: Path, opts: RunOptions) -> dict:
    """One full story run in this process; returns (and writes) its result dict."""
    from lightfall.stories.agents import run_actor, run_injected, run_verifier
    from lightfall.stories.app import SimApp
    from lightfall.stories.checks import evaluate
    from lightfall.stories.host import SimHost
    from lightfall.stories.model import load_story, story_hash
    from lightfall.stories.trace import StatePoller, Trace, attach_engine

    _register_truths()
    run_dir.mkdir(parents=True, exist_ok=True)
    story = load_story(story_path)
    result: dict[str, Any] = {"story": story.title, "file": str(story_path),
                              "hash": story_hash(story_path), "seed": seed,
                              "story_id": _story_id(story_path),
                              "role": story.sim.role, "started": datetime.now().isoformat(),
                              "inject": opts.inject, **{"lightfall": lightfall_version()}}
    trace = Trace(run_dir / "trace.jsonl")
    t0 = time.monotonic()
    try:
        with SimApp(seed=seed, role=story.sim.role, workdir=run_dir / "work") as sim:
            host = SimHost(sim)
            _apply_sim_set(sim, story.sim.set)
            _seed_logbook(story.sim.logbook)
            attach_engine(trace)
            if story.sim.faults:
                from lightfall.stories.faults import apply_faults

                apply_faults(sim, story.sim.faults, trace)
            poller = StatePoller(trace, sim.env.catalog)
            # --inject prompts the assistant directly; otherwise the actor plays the user
            # in the window (for driver: assistant, it talks to the assistant panel).
            if opts.inject:
                drv = run_injected(story, host, trace, assistant=opts.assistant,
                                   model=opts.assistant_model)
                result["assistant"] = {"text": drv.final_text, "metrics": drv.metrics(),
                                       "agent": drv.resolved, "errors": drv.errors}
                actor_na = None
            else:
                act = run_actor(story, host, trace, actor=opts.actor)
                result["actor"] = {"text": act.drive.final_text, "steps": act.steps,
                                   "friction": act.friction, "metrics": act.drive.metrics(),
                                   "agent": act.drive.resolved, "errors": act.drive.errors}
                actor_na = act.not_applicable
            _settle(sim)
            final = poller.stop()
            result["checks"] = [dataclasses.asdict(evaluate(c, trace.events, final, sim.env))
                                for c in story.checks]
            verdicts, ver = ([], None) if actor_na else run_verifier(
                story, host, trace, verifier=opts.verifier)
            result["verdicts"] = [dataclasses.asdict(v) for v in verdicts]
            if ver is not None:
                result["verifier"] = {"metrics": ver.metrics(), "agent": ver.resolved,
                                      "errors": ver.errors}
            _save_screenshot(sim, run_dir)
            result["moved"] = _moved(trace)
            result["runs"] = [{"uid": e.get("uid"), "plan": e.get("plan")}
                              for e in trace.query(kind="run_start", limit=10_000)]
            result["not_applicable"] = actor_na
            result["outcome"] = outcome(result)
    except Exception as e:  # noqa: BLE001 - a harness fault is an outcome, not a crash
        logger.exception("story run failed")
        result["outcome"] = "error"
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()[-4000:]
    finally:
        trace.close()
    result["wall_s"] = round(time.monotonic() - t0, 1)
    (run_dir / "result.json").write_text(json.dumps(result, indent=1, default=str),
                                         encoding="utf-8")
    return result


def _seed_logbook(entries) -> None:
    """Write ``sim.logbook`` entries into the run's isolated logbook (tag ``seed``)."""
    if not entries:
        return
    from lightfall.auth.session import SessionManager
    from lightfall.logbook.client import LogbookClient

    client = LogbookClient.get_instance()
    client.init()
    user = getattr(SessionManager.get_instance().current_user, "username", None) or "anonymous"
    book = client.get_or_create_logbook(user)
    for e in entries:
        eid = client.create_entry(book, title=e.title, tags=[*e.tags, "seed"])
        client.add_fragment(eid, kind="text", content=e.text)


def _story_id(path: Path) -> str:
    from lightfall.stories.sources import story_identity

    try:
        return story_identity(path)
    except Exception:  # noqa: BLE001 - identity is a convenience, never a failure
        return str(Path(path).resolve())


def outcome(result: dict) -> str:
    if result.get("aborted"):
        return "aborted"
    if result.get("not_applicable"):
        return "not_applicable"
    if any(not c["passed"] for c in result.get("checks", []) if c.get("applicable", True)):
        return "failed"
    if any(v["verdict"] != "pass" for v in result.get("verdicts", [])):
        return "failed"
    return "passed"


def _moved(trace) -> dict[str, dict]:
    moved: dict[str, dict] = {}
    for e in trace.query(kind="device_change", limit=100_000):
        m = moved.setdefault(e["name"], {"first": e.get("old"), "last": e.get("new"),
                                         "changes": 0})
        m["last"] = e.get("new")
        m["changes"] += 1
    return moved


def _save_screenshot(sim, run_dir: Path) -> None:
    import base64

    from lightfall.claude.tools.screenshot import capture_screenshot_b64

    try:
        data = capture_screenshot_b64(sim.window)
        if data:
            (run_dir / "screenshots").mkdir(exist_ok=True)
            (run_dir / "screenshots" / "final.png").write_bytes(base64.b64decode(data))
    except Exception:  # noqa: BLE001
        logger.debug("story: final screenshot failed", exc_info=True)


def _register_truths() -> None:
    try:
        import lightfall.stories.truths  # noqa: F401 - registers hidden-truth providers
    except ImportError:
        pass


# --- parent: repeats in child processes --------------------------------------------------

def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")[:40] or "story"


def run_story(path: str | Path, *, repeat: int | None = None, seeds: list[str] | None = None,
              opts: RunOptions | None = None, out_root: Path | None = None) -> dict:
    from lightfall.stories.model import load_story
    from lightfall.stories.report import write_report

    path = Path(path).resolve()
    story = load_story(path)
    opts = opts or RunOptions()
    n = repeat or story.repeat
    if seeds:
        run_seeds = [seeds[i % len(seeds)] for i in range(max(n, len(seeds)))]
    elif n > 1:
        run_seeds = [f"{story.sim.seed or 's'}{i}" for i in range(n)]
    else:
        run_seeds = [story.sim.seed]
    root = (out_root or RESULTS_ROOT) / (
        f"{datetime.now():%Y-%m-%dT%H%M%S}-{_slug(path.stem.replace('.story', ''))}")
    root.mkdir(parents=True, exist_ok=True)
    results = []
    for i, seed in enumerate(run_seeds):
        run_dir = root / f"run-{i + 1:02d}"
        cmd = [sys.executable, "-m", "lightfall.stories", "_run-one", str(path),
               "--run-dir", str(run_dir)]
        if seed:
            cmd += ["--seed", str(seed)]
        for flag, value in (("--actor", opts.actor), ("--verifier", opts.verifier),
                            ("--assistant", opts.assistant),
                            ("--assistant-model", opts.assistant_model)):
            if value:
                cmd += [flag, value]
        if opts.inject:
            cmd.append("--inject")
        logger.info("story run {}/{} (seed {}): {}", i + 1, len(run_seeds), seed, run_dir)
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
        with open(run_dir.parent / f"run-{i + 1:02d}.log", "w", encoding="utf-8") as log:
            proc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
        rfile = run_dir / "result.json"
        if rfile.exists():
            results.append(json.loads(rfile.read_text(encoding="utf-8")))
        else:
            results.append({"outcome": "error", "seed": seed, "story": story.title,
                            "error": f"run process exited {proc.returncode} without a "
                                     f"result; see {run_dir.name}.log"})
    summary = write_report(root, story, path, results)
    return {"dir": str(root), **summary}
