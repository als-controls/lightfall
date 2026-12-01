"""Session settings: per-session choice > spec > Settings -> Assistant."""

from pathlib import Path

import pytest

from lightfall.agents import session_settings as ss
from lightfall.agents.spec import AgentSpec


def _spec(**kw) -> AgentSpec:
    base = {"name": "a", "description": "d", "prompt": "p", "scope": "core",
            "source_path": Path("a.md")}
    base.update(kw)
    return AgentSpec(**base)


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(ss, "settings_backend", lambda: "claude-code")
    monkeypatch.setattr(ss, "settings_model", lambda b: "opus" if b == "claude-code" else None)
    monkeypatch.setattr(ss, "settings_effort", lambda b: "high")
    monkeypatch.setattr(ss, "settings_max_turns", lambda: 20)
    monkeypatch.setattr(ss, "backend_ready", lambda b: b == "claude-code")


def test_settings_when_spec_is_silent():
    r = ss.resolve(_spec())
    assert (r.backend, r.model, r.effort, r.max_turns) == ("claude-code", "opus", "high", 20)
    assert set(r.source.values()) == {"settings"}


def test_spec_beats_settings():
    r = ss.resolve(_spec(model="sonnet", effort="low", max_turns=40))
    assert (r.model, r.effort, r.max_turns) == ("sonnet", "low", 40)
    assert r.source == {"backend": "settings", "model": "spec", "effort": "spec",
                        "max_turns": "spec"}


def test_session_beats_spec():
    r = ss.resolve(_spec(model="sonnet"), model="haiku", max_turns=5)
    assert (r.model, r.max_turns) == ("haiku", 5)
    assert r.source["model"] == "session" and r.source["max_turns"] == "session"


def test_spec_model_that_does_not_fit_the_backend_falls_back():
    r = ss.resolve(_spec(model="gemini-4-argon-high"))
    assert r.model == "opus" and r.source["model"] == "settings"


def test_spec_backend_not_installed_falls_back():
    r = ss.resolve(_spec(backend="agy", model="gemini-4-argon-high"))
    assert r.backend == "claude-code" and r.source["backend"] == "settings"
    assert r.model == "opus"  # the gemini model no longer fits


def test_spec_backend_used_when_ready(monkeypatch):
    monkeypatch.setattr(ss, "backend_ready", lambda b: True)
    r = ss.resolve(_spec(backend="agy", model="gemini-4-argon-high"))
    assert (r.backend, r.model) == ("agy", "gemini-4-argon-high")


def test_opus_only_effort_on_sonnet_falls_back():
    r = ss.resolve(_spec(model="sonnet", effort="max"))
    assert r.effort == "high" and r.source["effort"] == "settings"


def test_no_spec_at_all():
    r = ss.resolve(None, model="sonnet")
    assert r.model == "sonnet" and r.source["model"] == "session"
