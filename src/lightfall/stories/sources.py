"""Where stories come from (spec §14): the user's own folder, shared scoped content (the
``story`` content type), and plugin packages (the ``lightfall_stories`` entry points).

A story's content name is its file name without ``.story.yaml``."""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import os
from dataclasses import dataclass
from pathlib import Path

from lightfall.utils.logging import logger

SUFFIXES = (".story.yaml", ".story.yml")
ENTRY_POINT_GROUP = "lightfall_stories"
STORIES_DIR_ENV = "LIGHTFALL_STORIES_DIR"


def story_name(path: Path) -> str:
    """``check-diode`` for ``check-diode.story.yaml``."""
    name = path.name
    for suffix in SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return path.stem


def is_story_file(path: Path) -> bool:
    return path.is_file() and path.name.endswith(SUFFIXES)


def user_stories_dir() -> Path:
    """My stories: ``~/lightfall/stories`` (a headless run points it at its work folder)."""
    override = os.environ.get(STORIES_DIR_ENV)
    if override:
        return Path(override)
    return Path.home() / "lightfall" / "stories"


def local_story_files(root: Path | None = None) -> list[Path]:
    """The publishable stories: top-level story files in my stories (not results/)."""
    root = root if root is not None else user_stories_dir()
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if is_story_file(p) and not p.name.startswith("_"))


# --- shared (scoped content) ------------------------------------------------------------

@dataclass(frozen=True)
class SharedStory:
    name: str
    scope: str  # "facility", "beamline:7.0.1", "branch:7.0.1.1"
    revision: int | None
    path: Path


def shared_stories() -> list[SharedStory]:
    """Installed ``story`` items for this machine's bind, facility first, branch last."""
    from lightfall.content.sources import default_synced_items

    return [SharedStory(i.name, i.source, i.revision, i.path)
            for i in default_synced_items("story")]


# --- plugin packages ----------------------------------------------------------------------

@dataclass(frozen=True)
class PluginStories:
    label: str
    dist: str
    root: Path

    def files(self) -> list[Path]:
        out: set[Path] = set()
        for suffix in SUFFIXES:
            out.update(p for p in self.root.rglob(f"*{suffix}") if p.is_file())
        return sorted(out)


def plugin_story_dirs() -> list[PluginStories]:
    """Every folder offered through ``lightfall_stories`` entry points, in name order.

    Each entry point loads to a package whose resource folder holds story files. One that
    fails to load is skipped with a warning."""
    try:
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception as exc:  # noqa: BLE001
        logger.warning("plugin stories: reading entry points failed: {}", exc)
        return []
    out: list[PluginStories] = []
    for ep in sorted(eps, key=lambda e: e.name):
        try:
            root = Path(str(importlib.resources.files(ep.load())))
        except Exception as exc:  # noqa: BLE001 - one bad entry point must not break the rest
            logger.warning("{} entry point '{}' ({}) failed to load: {}", ENTRY_POINT_GROUP,
                           ep.name, ep.value, exc)
            continue
        if not root.is_dir():
            logger.warning("{} entry point '{}': {} is not a folder", ENTRY_POINT_GROUP,
                           ep.name, root)
            continue
        dist = getattr(getattr(ep, "dist", None), "name", None) or ep.name
        out.append(PluginStories(_label(ep.name, dist), dist, root))
    return out


def _label(ep_name: str, dist: str) -> str:
    # lightfall-endstation-7011 -> "endstation 7011"; fall back to the entry point name.
    base = dist[len("lightfall-"):] if dist.startswith("lightfall-") else dist
    return base.replace("-", " ").replace("_", " ") or ep_name


# --- identity (history across revisions) --------------------------------------------------

def story_identity(path: Path) -> str:
    """A key that stays the same across a shared story's revisions and a plugin's installs:
    ``content:<name>`` under the content store, ``plugin:<dist>:<relative path>`` under a
    plugin's folder, else the resolved path."""
    p = Path(path).resolve()
    try:
        from lightfall.content.store import default_content_dir

        p.relative_to(default_content_dir().resolve())
        return f"content:{story_name(p)}"
    except (ValueError, OSError):
        pass
    for plug in _cached_plugins():
        try:
            rel = p.relative_to(plug.root.resolve())
            return f"plugin:{plug.dist}:{rel.as_posix()}"
        except ValueError:
            continue
    return str(p)


_PLUGINS: list[PluginStories] | None = None


def _cached_plugins() -> list[PluginStories]:
    global _PLUGINS
    if _PLUGINS is None:
        _PLUGINS = plugin_story_dirs()
    return _PLUGINS
