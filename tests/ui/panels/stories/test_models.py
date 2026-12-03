"""Stories panel models: sources, library scan, history, validation, serialization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lightfall.stories.model import load_story, story_hash
from lightfall.ui.panels.stories import models

REPO_STORIES = Path(__file__).parents[4] / "stories"

GOOD = """title: Move it
tags: [smoke]
story: Set sample_lift to 5.
expect:
  - sample_lift ends at 5.
"""


@pytest.fixture
def tree(tmp_path):
    user, extra = tmp_path / "mine", tmp_path / "shared"
    user.mkdir()
    (extra / "sub").mkdir(parents=True)
    (user / "a.story.yaml").write_text(GOOD, encoding="utf-8")
    (extra / "sub" / "b.story.yaml").write_text(GOOD.replace("Move it", "Other"),
                                                encoding="utf-8")
    (extra / "bad.story.yaml").write_text("title: Broken\nstory: x\nrepeat: 0\n",
                                          encoding="utf-8")
    (extra / "notes.yaml").write_text("x: 1\n", encoding="utf-8")
    return user, extra


def test_sources_order_user_first_then_folders_then_recent(tree, tmp_path):
    user, extra = tree
    lone = tmp_path / "lone.story.yaml"
    lone.write_text(GOOD, encoding="utf-8")
    srcs = models.sources(user, [extra], [str(lone), str(extra / "sub" / "b.story.yaml")],
                          shared=[], plugins=[])
    assert [(s.kind, s.path) for s in srcs] == [("user", user), ("folder", extra),
                                                ("recent", lone)]
    assert srcs[0].writable


def test_scan_lists_invalid_files_with_their_error(tree, tmp_path):
    user, extra = tree
    rows = models.scan(models.sources(user, [extra], [], shared=[], plugins=[]),
                       root=tmp_path / "results")
    by_title = {r.title: r for r in rows}
    assert set(by_title) == {"Move it", "Other", "bad"}
    assert "repeat" in by_title["bad"].error
    assert by_title["Move it"].history.label() == "never run"


def test_title_clash_is_flagged(tree):
    user, extra = tree
    (extra / "dup.story.yaml").write_text(GOOD, encoding="utf-8")
    rows = models.scan(models.sources(user, [extra], [], shared=[], plugins=[]))
    assert {r.path.name for r in rows if r.clash} == {"a.story.yaml", "dup.story.yaml"}


def _result(root: Path, name: str, story: Path, passed: int, total: int, started: str,
            hsh: str, live=False):
    d = root / name
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "passed": passed, "total": total, "cost_usd": 0.2,
        "outcomes": {"passed": passed, "failed": total - passed} if total - passed else
        {"passed": passed},
        "runs": [{"file": str(story), "hash": hsh, "started": started, "live": live}]}),
        encoding="utf-8")


def test_history_counts_recent_invocations_and_flags_an_edited_story(tree, tmp_path):
    user, _ = tree
    story = user / "a.story.yaml"
    root = tmp_path / "results"
    h = story_hash(story)
    _result(root, "r1", story, 1, 1, "2026-12-01T10", h)
    _result(root, "r2", story, 0, 1, "2026-12-01T11", h)
    _result(root, "r3", story, 2, 2, "2026-12-01T12", "old", live=True)
    hist = models.history(story, h, root)
    assert (hist.passed, hist.total, hist.last_outcome, hist.stale) == (2, 3, "passed", True)
    assert hist.label() == "2/3 (earlier version)"
    latest = models.results_for(story, root)[0]
    assert latest.live and latest.dir.name == "r3"


def test_validate_reports_the_first_problem():
    story, err = models.validate({"title": "x", "story": "y", "repeat": 0})
    assert story is None and err.startswith("repeat:")
    story, err = models.parse_text("title: [unclosed")
    assert story is None and err.startswith("YAML:")


@pytest.mark.parametrize("path", sorted(REPO_STORIES.rglob("*.story.yaml")),
                         ids=lambda p: p.name)
def test_starter_stories_round_trip(path, tmp_path):
    story = load_story(path)
    text = models.serialize(story)
    again, err = models.parse_text(text)
    assert err is None, text
    assert again.model_dump() == story.model_dump()


def test_field_order_covers_every_story_field():
    from lightfall.stories.model import Story

    assert set(models.FIELD_ORDER) >= set(Story.model_fields) - {"source_path"}, (
        set(Story.model_fields) - set(models.FIELD_ORDER))


def test_serialize_keeps_field_order_and_drops_defaults():
    story, _ = models.validate({"story": "Do it.\nThen more.", "title": "T",
                                "expect": ["e"], "repeat": 1})
    text = models.serialize(story)
    assert text.index("title:") < text.index("story:") < text.index("expect:")
    assert "repeat" not in text and "agents" not in text
    assert "story: |" in text


def test_save_text_is_atomic_and_free_path_avoids_clobbering(tmp_path):
    p = models.free_path(tmp_path, "Move it!")
    assert p.name == "move-it.story.yaml"
    models.save_text(p, GOOD)
    assert models.free_path(tmp_path, "Move it!").name == "move-it-2.story.yaml"
    assert p.read_text(encoding="utf-8") == GOOD
    assert not list(tmp_path.glob(".tmp-*"))


def test_template_is_a_valid_story():
    story, err = models.parse_text(models.TEMPLATE)
    assert err is None and story.title == "New story"


def test_shared_and_plugin_sources_are_read_only_and_ordered(tree, tmp_path):
    from lightfall.stories.sources import PluginStories, SharedStory

    user, extra = tree
    store = tmp_path / "content"
    fac = store / "facility" / "story" / "fac@1" / "fac.story.yaml"
    br = store / "branch-7.0.1.1" / "story" / "check@3" / "check.story.yaml"
    for p, title in ((fac, "Facility one"), (br, "Move it")):
        p.parent.mkdir(parents=True)
        p.write_text(GOOD.replace("Move it", title), encoding="utf-8")
    plug = tmp_path / "plug"
    (plug / "ui").mkdir(parents=True)
    (plug / "ui" / "p.story.yaml").write_text(GOOD.replace("Move it", "Plugin one"),
                                              encoding="utf-8")
    shared = [SharedStory("fac", "facility", 1, fac),
              SharedStory("check", "branch:7.0.1.1", 3, br)]
    plugins = [PluginStories("endstation 7011", "lightfall-endstation-7011", plug)]
    srcs = models.sources(user, [extra], [], shared=shared, plugins=plugins)
    assert [(s.kind, s.name, s.writable) for s in srcs] == [
        ("user", "My stories", True), ("shared", "Shared: branch 7.0.1.1", False),
        ("shared", "Shared: facility", False), ("plugin", "endstation 7011 (plugin)", False),
        ("folder", "shared", True)]
    rows = models.scan(srcs, root=tmp_path / "results")
    by_title = {r.title: r for r in rows}
    assert by_title["Move it"].clash  # mine and the branch copy share a title
    shared_row = next(r for r in rows if r.source.kind == "shared" and r.title == "Move it")
    assert shared_row.revision == 3 and not shared_row.writable


def test_history_follows_a_shared_story_across_revisions(tmp_path, monkeypatch):
    from lightfall.content import store
    from lightfall.stories import sources

    monkeypatch.setattr(store, "default_content_dir", lambda: tmp_path / "content")
    monkeypatch.setattr(sources, "_PLUGINS", [])
    r1 = tmp_path / "content" / "b" / "story" / "check@1" / "check.story.yaml"
    r2 = tmp_path / "content" / "b" / "story" / "check@2" / "check.story.yaml"
    for p in (r1, r2):
        p.parent.mkdir(parents=True)
        p.write_text(GOOD, encoding="utf-8")
    root = tmp_path / "results"
    d = root / "old"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "passed": 1, "total": 1, "outcomes": {"passed": 1},
        "runs": [{"file": str(r1), "story_id": "content:check", "hash": "h1",
                  "started": "2026-12-01"}]}), encoding="utf-8")
    models._HISTORY_CACHE.clear()
    hist = models.history(r2, story_hash(r2), root)
    assert (hist.passed, hist.total, hist.stale) == (1, 1, True)
