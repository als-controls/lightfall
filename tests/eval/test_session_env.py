"""Evaluations started inside a Claude Code session don't leak its state to their agents."""

from __future__ import annotations

import os

from lightfall.eval import environment as envmod

LEAKY = {"CLAUDECODE": "1", "CLAUDE_CODE_TASK_LIST_ID": "dev-list",
         "CLAUDE_CODE_SSE_PORT": "1234", "CLAUDE_AGENT_SDK_VERSION": "x"}
KEPT = {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CODE_USE_BEDROCK": "0", "PATH": "p"}


def test_inherited_session_env_and_clean_env():
    environ = {**LEAKY, **KEPT}
    assert set(envmod.inherited_session_env(environ)) == set(LEAKY)
    assert envmod.clean_env(environ) == KEPT


def test_sim_environment_strips_and_restores(monkeypatch):
    for k, v in LEAKY.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    seen = {}
    # Stop after the env step: the sim itself isn't needed to test this.
    monkeypatch.setattr(envmod, "_qapp", lambda: (_ for _ in ()).throw(RuntimeError("stop")))
    env = envmod.SimEnvironment(role=None)
    try:
        env.__enter__()
    except RuntimeError:
        seen = {k: os.environ.get(k) for k in [*LEAKY, "CLAUDE_CODE_OAUTH_TOKEN"]}
    assert all(seen[k] is None for k in LEAKY) and seen["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    env.close()
    assert all(os.environ.get(k) == v for k, v in LEAKY.items())


def test_run_many_subprocesses_get_a_clean_env(monkeypatch, tmp_path):
    from lightfall.eval import runner

    monkeypatch.setenv("CLAUDE_CODE_TASK_LIST_ID", "dev-list")
    calls = []
    monkeypatch.setattr(runner.subprocess, "run", lambda cmd, env, check: calls.append(env))
    runner.run_many("x", [], [None], tmp_path / "out.jsonl")
    assert "CLAUDE_CODE_TASK_LIST_ID" not in calls[0]
    assert calls[0]["QT_QPA_PLATFORM"] == "offscreen"
