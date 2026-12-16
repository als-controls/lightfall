"""The Stories panel's logic, without Qt: where stories come from, the library rows and
their history, validation, YAML serialization and saving. ``panel.py`` is the Qt glue."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from lightfall.utils.logging import logger

FOLDERS_PREF = "stories.folders"
HISTORY_LIMIT = 10
PATTERNS = ("*.story.yaml", "*.story.yml")


def user_stories_dir() -> Path:
    from lightfall.stories.sources import user_stories_dir as mine

    return mine()


def results_root() -> Path:
    from lightfall.stories.runner import RESULTS_ROOT

    return RESULTS_ROOT


# --- sources ------------------------------------------------------------------------------

@dataclass(frozen=True)
class StorySource:
    name: str
    path: Path
    writable: bool
    kind: str  # "user" | "shared" | "plugin" | "folder" | "recent"
    #: Explicit files (shared and plugin sources); else the folder is searched.
    files: tuple[Path, ...] | None = None
    #: Shared sources: content revision per file.
    revisions: tuple[tuple[Path, int | None], ...] = ()


def _prefs() -> Any:
    from lightfall.ui.preferences.manager import PreferencesManager

    return PreferencesManager.get_instance()


def folders() -> list[Path]:
    try:
        value = _prefs().get(FOLDERS_PREF, []) or []
    except Exception:  # noqa: BLE001
        value = []
    return [Path(str(v)) for v in value]


def add_folder(path: Path) -> None:
    current = [str(p) for p in folders()]
    if str(path) not in current:
        _prefs().set(FOLDERS_PREF, [*current, str(path)])


def remove_folder(path: Path) -> None:
    _prefs().set(FOLDERS_PREF, [str(p) for p in folders() if p != path])


def _writable(path: Path) -> bool:
    return path.exists() and os.access(path, os.W_OK)


def _scope_label(scope: str) -> str:
    kind, _, name = scope.partition(":")
    return f"Shared: {kind} {name}".strip() if name else f"Shared: {kind}"


def shared_sources(shared: list | None = None) -> list[StorySource]:
    """One read-only source per shared scope, the most specific (branch) first."""
    from lightfall.stories.sources import shared_stories

    items = shared_stories() if shared is None else shared
    by_scope: dict[str, list] = {}
    for item in items:
        by_scope.setdefault(item.scope, []).append(item)
    out = []
    for scope in reversed(list(by_scope)):  # synced items come facility first
        group = by_scope[scope]
        out.append(StorySource(_scope_label(scope), group[0].path.parent, False, "shared",
                               files=tuple(i.path for i in group),
                               revisions=tuple((i.path, i.revision) for i in group)))
    return out


def plugin_sources(plugins: list | None = None) -> list[StorySource]:
    from lightfall.stories.sources import plugin_story_dirs

    out = []
    for p in plugin_story_dirs() if plugins is None else plugins:
        files = tuple(p.files())
        if files:
            out.append(StorySource(f"{p.label} (plugin)", p.root, False, "plugin", files=files))
    return out


def sources(user_dir: Path | None = None, extra: list[Path] | None = None,
            recent: list[str] | None = None, *, shared: list | None = None,
            plugins: list | None = None) -> list[StorySource]:
    """My stories, then shared scopes (branch, beamline, facility), then plugins, then
    added folders, then recent files outside all of them. ``shared`` / ``plugins``
    override discovery (tests); pass ``[]`` to leave a tier out."""
    user_dir = user_dir or user_stories_dir()
    user_dir.mkdir(parents=True, exist_ok=True)
    out = [StorySource("My stories", user_dir, True, "user")]
    try:
        out += shared_sources(shared)
    except Exception as e:  # noqa: BLE001 - no content store yet, offline, ...
        logger.debug("stories: shared stories unavailable: {}", e)
    try:
        out += plugin_sources(plugins)
    except Exception as e:  # noqa: BLE001
        logger.debug("stories: plugin stories unavailable: {}", e)
    for f in (folders() if extra is None else extra):
        if f.exists() and f.resolve() != user_dir.resolve():
            out.append(StorySource(f.name or str(f), f, _writable(f), "folder"))
    if recent is None:
        from lightfall.stories.ui.menu import _recent

        recent = _recent()
    roots = [s.path.resolve() for s in out if s.files is None]
    listed = {f.resolve() for s in out for f in (s.files or ())}
    for r in recent:
        p = Path(r)
        if p.exists() and p.resolve() not in listed and not any(_inside(p, root) for root in roots):
            out.append(StorySource(p.name, p, _writable(p.parent), "recent"))
    return out


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
        return True
    except ValueError:
        return False


def story_files(source: StorySource) -> list[Path]:
    if source.files is not None:
        return list(source.files)
    if source.path.is_file():
        return [source.path]
    files: set[Path] = set()
    for pattern in PATTERNS:
        files.update(source.path.rglob(pattern))
    return sorted(files)


# --- history ------------------------------------------------------------------------------

@dataclass
class Result:
    dir: Path
    live: bool
    outcome: str  # of the whole invocation: passed when every run passed
    passed: int
    total: int
    cost: float
    started: str
    hash: str


_HISTORY_CACHE: dict[Path, tuple[float, dict[str, list[Result]]]] = {}


def _index(root: Path) -> dict[str, list[Result]]:
    """All results under *root*, keyed by resolved story file (newest first). Cached on
    the root folder's mtime, which changes when a result folder is added."""
    try:
        mtime = root.stat().st_mtime
    except OSError:
        return {}
    cached = _HISTORY_CACHE.get(root)
    if cached and cached[0] == mtime:
        return cached[1]
    index: dict[str, list[Result]] = {}
    for f in root.glob("*/result.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        runs = data.get("runs") or []
        if not runs:
            continue
        first = runs[0]
        total = int(data.get("total") or len(runs))
        passed = int(data.get("passed") or 0)
        key = first.get("story_id") or (
            str(Path(first.get("file", "")).resolve()) if first.get("file") else "")
        outcomes = data.get("outcomes") or {}
        outcome = ("passed" if total and passed == total else
                   "aborted" if outcomes.get("aborted") else
                   "error" if outcomes.get("error") and not passed else "failed")
        index.setdefault(key, []).append(Result(
            f.parent, bool(first.get("live")), outcome, passed, total,
            float(data.get("cost_usd") or 0.0), str(first.get("started", "")),
            str(first.get("hash", ""))))
    for results in index.values():
        results.sort(key=lambda r: r.started, reverse=True)
    _HISTORY_CACHE[root] = (mtime, index)
    return index


def results_for(path: Path, root: Path | None = None) -> list[Result]:
    """Results of the story at *path*: by its identity (stable across a shared story's
    revisions), plus older results recorded only by path."""
    from lightfall.stories.sources import story_identity

    index = _index(root or results_root())
    keys = dict.fromkeys([story_identity(path), str(Path(path).resolve())])
    out = [r for k in keys for r in index.get(k, [])]
    out.sort(key=lambda r: r.started, reverse=True)
    return out


@dataclass
class History:
    passed: int = 0
    total: int = 0
    last_outcome: str | None = None
    stale: bool = False  # the latest result ran an earlier version of the file

    def label(self) -> str:
        if not self.total:
            return "never run"
        return f"{self.passed}/{self.total}" + (" (earlier version)" if self.stale else "")


def history(path: Path, current_hash: str, root: Path | None = None) -> History:
    results = results_for(path, root)[:HISTORY_LIMIT]
    if not results:
        return History()
    return History(passed=sum(1 for r in results if r.outcome == "passed"),
                   total=len(results), last_outcome=results[0].outcome,
                   stale=results[0].hash != current_hash)


# --- library rows --------------------------------------------------------------------------

@dataclass
class StoryRow:
    source: StorySource
    path: Path
    title: str
    tags: list[str] = field(default_factory=list)
    driver: str = "ui"
    error: str | None = None
    history: History = field(default_factory=History)
    clash: bool = False
    revision: int | None = None  # shared stories

    @property
    def name(self) -> str:
        from lightfall.stories.sources import story_name

        return story_name(self.path)

    @property
    def writable(self) -> bool:
        return self.source.writable and _writable(self.path.parent)


def scan(srcs: list[StorySource], root: Path | None = None) -> list[StoryRow]:
    from lightfall.stories.model import StoryError, load_story, story_hash

    rows: list[StoryRow] = []
    for src in srcs:
        revisions = dict(src.revisions)
        for path in story_files(src):
            try:
                story = load_story(path)
            except StoryError as e:
                rows.append(StoryRow(src, path, path.name.split(".story")[0],
                                     error=str(e).split(": ", 1)[-1]))
                continue
            rows.append(StoryRow(src, path, story.title, list(story.tags), story.driver,
                                 history=history(path, story_hash(path), root),
                                 revision=revisions.get(path)))
    # The same title or content name in two places is marked (stories don't override
    # each other; a shared copy of my story, or the reverse, should be visible).
    groups: dict[str, list[StoryRow]] = {}
    for r in rows:
        groups.setdefault("t:" + r.title.casefold(), []).append(r)
        groups.setdefault("n:" + r.name.casefold(), []).append(r)
    for same in groups.values():
        if len({id(r) for r in same}) > 1:
            for r in same:
                r.clash = True
    return rows


# --- validation, serialization, saving ----------------------------------------------------

FIELD_ORDER = ("title", "tags", "author", "driver", "approvals", "given", "story", "operator",
               "operator_replies", "operator_interrupts", "expect", "checks", "touches", "sim",
               "agents", "repeat", "timeout_s", "max_turns")
PROSE = {"given", "story", "operator"}


def validate(data: dict) -> tuple[Any, str | None]:
    """(Story, None) or (None, the first problem as 'field: message')."""
    from lightfall.stories.model import Story

    try:
        story = Story.model_validate(data)
    except ValidationError as e:
        err = e.errors()[0]
        where = ".".join(str(p) for p in err["loc"]) or "(story)"
        return None, f"{where}: {err['msg']}"
    for key, what in (("title", "a title"), ("story", "what the person does")):
        if not str(getattr(story, key) or "").strip():
            return None, f"{key}: write {what}"
    return story, None


def parse_text(text: str) -> tuple[Any, str | None]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return None, f"YAML: {str(e).splitlines()[0]}"
    if not isinstance(data, dict):
        return None, "a story is a YAML mapping (title, story, expect, ...)"
    return validate(data)


class _Literal(str):
    pass


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Literal, lambda d, s: d.represent_scalar(
    "tag:yaml.org,2002:str", str(s), style="|" if "\n" in s else ">"))


def to_data(story) -> dict:
    """The story as a plain mapping in ``FIELD_ORDER``, defaults left out."""
    from lightfall.stories.model import Story

    dumped = story.model_dump(mode="json", exclude_defaults=True)
    defaults = Story(title="x", story="x").model_dump(mode="json")
    out: dict = {}
    for key in FIELD_ORDER:
        if key not in dumped or dumped[key] == defaults.get(key):
            if key not in ("title", "story"):
                continue
        value = dumped.get(key, getattr(story, key))
        if key == "checks":
            value = [{c["kind"]: c["spec"]} for c in value]
        if key in PROSE and isinstance(value, str) and value:
            value = _Literal(value.rstrip() + ("\n" if "\n" in value.strip() else ""))
        out[key] = value
    return out


def serialize(story) -> str:
    return yaml.dump(to_data(story), Dumper=_Dumper, sort_keys=False, allow_unicode=True,
                     width=92, default_flow_style=None)


def save_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically (a temp file in the same folder, then replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".story.yaml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            logger.debug("stories: temp file cleanup failed")
        raise


def slug(title: str) -> str:
    s = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    return s[:50] or "story"


def free_path(folder: Path, title: str) -> Path:
    base = folder / f"{slug(title)}.story.yaml"
    path, i = base, 2
    while path.exists():
        path = folder / f"{slug(title)}-{i}.story.yaml"
        i += 1
    return path


TEMPLATE = """title: New story
tags: [user-story]
story: >-
  Describe what a person does in Lightfall, in the words you would use to ask someone
  at the beamline.
expect:
  - What should be true at the end.
"""
