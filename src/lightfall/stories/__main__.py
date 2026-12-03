"""``python -m lightfall.stories run|validate|schema|summary|compare|friction``."""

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

    def results_args(p):
        p.add_argument("--results", type=Path,
                       help="results root (default ~/lightfall/stories/results)")
        p.add_argument("--story", help="story id, title or file name (glob)")
        p.add_argument("--since", help="only runs started on or after this date (YYYY-MM-DD)")

    summ = sub.add_parser("summary", help="pass rates per story, model, version or agent")
    results_args(summ)
    summ.add_argument("--by", action="append", choices=("story", "model", "version", "agent"))
    summ.add_argument("--format", choices=("md", "csv", "json"), default="md")

    comp = sub.add_parser("compare", help="what changed between two models, versions or agents")
    results_args(comp)
    for key in ("model", "version", "agent"):
        comp.add_argument(f"--{key}", action="append")

    fric = sub.add_parser("friction", help="write the friction backlog (friction.md)")
    results_args(fric)
    fric.add_argument("--out", type=Path, help="where to write (default <results>/friction.md)")
    fric.add_argument("--digest", action="store_true",
                      help="let the friction-digest agent merge groups and summarize them")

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

    if args.command in ("summary", "compare", "friction"):
        return _report(args)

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


def _report(args) -> int:
    from lightfall.stories import results as res
    from lightfall.stories.runner import RESULTS_ROOT

    root = args.results or RESULTS_ROOT
    records = res.select(res.load_results(root), story=args.story, since=args.since)
    if not records:
        print(f"no story results under {root}")
        return 1
    if args.command == "summary":
        by = tuple(args.by or ("story", "model"))
        rows = res.summarize(records, by)
        if args.format == "json":
            print(json.dumps(res.as_dicts(rows), indent=1, default=str))
        elif args.format == "csv":
            print(",".join([*by, "passed", "total", "low", "high", "median_cost"]))
            for r in rows:
                print(",".join([*r.group, str(r.passed), str(r.total), f"{r.low:.3f}",
                                f"{r.high:.3f}", f"{r.median_cost:.4f}"]))
        else:
            print(res.summary_markdown(rows, by))
        return 0
    if args.command == "compare":
        picked = [(k, v) for k in ("model", "version", "agent") for v in (getattr(args, k) or [])]
        keys = {k for k, _ in picked}
        if len(picked) != 2 or len(keys) != 1:
            print("compare takes exactly two values of one key, e.g. --model sonnet --model opus")
            return 2
        key = keys.pop()
        a, b = (v for _, v in picked)
        changes = res.compare(records, key, a, b)
        if not changes:
            print(f"no story has runs under both {key} {a} and {b}")
            return 1
        print(res.compare_markdown(changes, a, b))
        return 0
    from lightfall.stories import friction

    groups = friction.group(friction.collect(records))
    if args.digest:
        from lightfall.stories.digest import digest_groups

        groups = digest_groups(groups)
    out = friction.write_backlog(groups, args.out or root / "friction.md")
    print(f"{sum(g.count for g in groups)} notes in {len(groups)} groups: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
