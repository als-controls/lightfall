"""The 'story' content type: local items, bundle round-trip, entry point, rows, old servers."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from lightfall.content import actions, publish
from lightfall.content.publish import LocalItem
from lightfall.content.sources import _entry_point
from lightfall.content.store import CONTENT_TYPES, valid_item

STORY = "title: Check the diode\nstory: Read DetectorDiodeCurrent.\n"


def test_story_is_a_content_type():
    assert "story" in CONTENT_TYPES and valid_item("story", "check-diode")


def test_local_items_are_top_level_story_files(tmp_path):
    stories = tmp_path / "stories"
    (stories / "results" / "2026-x").mkdir(parents=True)
    (stories / "sub").mkdir()
    (stories / "check-diode.story.yaml").write_text(STORY, encoding="utf-8")
    (stories / "sub" / "nested.story.yaml").write_text(STORY, encoding="utf-8")
    (stories / "results" / "2026-x" / "r.story.yaml").write_text(STORY, encoding="utf-8")
    (stories / "has space.story.yaml").write_text(STORY, encoding="utf-8")
    (stories / "notes.yaml").write_text("x: 1\n", encoding="utf-8")
    items = [i for i in publish.local_items(tmp_path) if i.type == "story"]
    assert [(i.name, i.path.name) for i in items] == [("check-diode", "check-diode.story.yaml")]


def test_bundle_round_trips_to_the_entry_point(tmp_path):
    src = tmp_path / "check-diode.story.yaml"
    src.write_text(STORY, encoding="utf-8")
    bundle = publish.build_bundle(LocalItem("story", "check-diode", src), tmp_path / "out")
    assert bundle.files == ("check-diode.story.yaml",) and bundle.file_count == 1
    folder = tmp_path / "installed" / "check-diode@1"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(bundle.path) as zf:
        zf.extractall(folder)
    entry = _entry_point("story", "check-diode", folder)
    assert entry is not None and entry.read_text(encoding="utf-8") == STORY
    assert _entry_point("story", "other", folder) is None


def test_story_rows_mark_the_same_name_in_two_places(tmp_path, monkeypatch):
    from lightfall.stories import sources

    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "check-diode.story.yaml").write_text(STORY, encoding="utf-8")
    shared = tmp_path / "store" / "check-diode@3" / "check-diode.story.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text(STORY, encoding="utf-8")
    monkeypatch.setenv(sources.STORIES_DIR_ENV, str(mine))
    monkeypatch.setattr(sources, "shared_stories", lambda: [
        sources.SharedStory("check-diode", "branch:7.0.1.1", 3, shared)])

    class Rev:
        def __call__(self, type_, name, source, path):
            return 3 if source.startswith("branch") else None

    rows = actions._story_rows(Rev())
    by_source = {r.source: r for r in rows}
    assert set(by_source) == {"branch:7.0.1.1", "local"}
    assert by_source["branch:7.0.1.1"].revision == 3
    assert by_source["local"].shadows == ("branch:7.0.1.1",)


def test_old_server_refusal_becomes_a_clear_message(tmp_path, monkeypatch):
    from lightfall.scopes.client import ScopesError

    src = tmp_path / "x.story.yaml"
    src.write_text(STORY, encoding="utf-8")
    item = LocalItem("story", "x", src)
    bundle = publish.build_bundle(item, tmp_path / "out")
    monkeypatch.setattr(actions, "refresh_sync", lambda: None)

    class Client:
        def publish_content(self, *a, **k):
            raise ScopesError("422: unknown content type 'story'", 422)

    with pytest.raises(ScopesError, match="doesn't accept story content yet"):
        actions.publish(Client(), item, bundle, "branch:7.0.1.1", message="m", author=None)


def test_identity_is_stable_across_revisions(tmp_path, monkeypatch):
    from lightfall.content import store
    from lightfall.stories import sources

    monkeypatch.setattr(store, "default_content_dir", lambda: tmp_path / "content")
    monkeypatch.setattr(sources, "_PLUGINS", [])
    r1 = tmp_path / "content" / "branch-7.0.1.1" / "story" / "check@1" / "check.story.yaml"
    r2 = tmp_path / "content" / "branch-7.0.1.1" / "story" / "check@2" / "check.story.yaml"
    assert sources.story_identity(r1) == sources.story_identity(r2) == "content:check"
    mine = tmp_path / "mine" / "check.story.yaml"
    assert sources.story_identity(mine) == str(mine.resolve())


def test_plugin_entry_points_list_story_files(tmp_path, monkeypatch):
    import importlib.metadata
    import sys

    from lightfall.stories import sources

    pkg = tmp_path / "fakepkg_stories"
    (pkg / "ui").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "ui" / "a.story.yaml").write_text(STORY, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("fakepkg_stories", None)

    class EP:
        def __init__(self, name, value):
            self.name, self.value = name, value
            self.dist = type("D", (), {"name": "lightfall-endstation-9999"})()

        def load(self):
            return importlib.import_module(self.value)

    monkeypatch.setattr(importlib.metadata, "entry_points",
                        lambda group=None: [EP("good", "fakepkg_stories"),
                                            EP("bad", "no_such_module_xyz")])
    found = sources.plugin_story_dirs()
    assert [(p.label, [f.name for f in p.files()]) for p in found] == \
        [("endstation 9999", ["a.story.yaml"])]
    monkeypatch.setattr(sources, "_PLUGINS", found)
    assert sources.story_identity(pkg / "ui" / "a.story.yaml") == \
        "plugin:lightfall-endstation-9999:ui/a.story.yaml"


def test_installed_7011_plugin_stories_resolve():
    from lightfall.stories import sources

    labels = [p.label for p in sources.plugin_story_dirs()]
    if not labels:
        pytest.skip("no plugin with lightfall_stories entry points installed")
    assert any("7011" in label for label in labels)
