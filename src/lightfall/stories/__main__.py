"""``python -m lightfall.stories run|validate|schema``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _story_files(target: Path) -> list[Path]:
    if target.is_dir():
        return sorted(target.rglob("*.story.yaml"))
    return [target]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lightfall.stories")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a story on the simulated beamline")
    run.add_argument("story", type=Path)
    run.add_argument("--repeat", type=int)
    run.add_argument("--seeds", help="comma-separated sim seeds, one per run")
    run.add_argument("--inject", action="store_true",
                     help="prompt the assistant directly instead of an actor in the window")
    for flag in ("--actor", "--verifier", "--assistant", "--assistant-model"):
        run.add_argument(flag)
    run.add_argument("--out", type=Path, help="results root (default ~/lightfall/stories/results)")

    val = sub.add_parser("validate", help="check story files")
    val.add_argument("target", type=Path)
    sub.add_parser("schema", help="print the story file JSON Schema")

    one = sub.add_parser("_run-one")  # internal: one run in this process
    one.add_argument("story", type=Path)
    one.add_argument("--run-dir", type=Path, required=True)
    one.add_argument("--seed")
    one.add_argument("--inject", action="store_true")
    for flag in ("--actor", "--verifier", "--assistant", "--assistant-model"):
        one.add_argument(flag)

    args = parser.parse_args(argv)

    if args.command == "schema":
        from lightfall.stories.model import json_schema

        print(json.dumps(json_schema(), indent=1))
        return 0

    if args.command == "validate":
        from lightfall.stories.model import StoryError, load_story

        bad = 0
        for f in _story_files(args.target):
            try:
                s = load_story(f)
                print(f"ok    {f}  ({s.title})")
            except StoryError as e:
                bad += 1
                print(f"error {e}")
        return 1 if bad else 0

    from lightfall.stories.runner import RunOptions

    opts = RunOptions(inject=args.inject, actor=args.actor, verifier=args.verifier,
                      assistant=args.assistant, assistant_model=args.assistant_model)

    if args.command == "_run-one":
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from lightfall.stories.runner import run_once

        result = run_once(args.story.resolve(), args.seed, args.run_dir, opts)
        sys.stdout.flush()
        os._exit(0 if result.get("outcome") != "error" else 2)

    from lightfall.stories.runner import run_story

    seeds = [s for s in (args.seeds or "").split(",") if s] or None
    summary = run_story(args.story, repeat=args.repeat, seeds=seeds, opts=opts,
                        out_root=args.out)
    print(f"{summary['passed']}/{summary['total']} passed  {summary['outcomes']}  "
          f"${summary['cost_usd']:.3f}")
    print(f"report: {Path(summary['dir']) / 'report.md'}")
    if summary["outcomes"].get("error"):
        return 2
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
