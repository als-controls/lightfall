"""Which backend, model, effort and turn limit a session runs with.

One rule for every session of every agent, per setting:

    per-session choice  >  the agent's spec  >  Settings -> Assistant

Connection and safety settings (API key, base URL, agy paths, sign-in, permission mode)
are never taken from a spec; they stay in Settings -> Assistant only.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lightfall.agents.spec import AgentSpec
from lightfall.utils.logging import logger

CLAUDE_CODE = "claude-code"
AGY = "agy"
_CLAUDE_ALIASES = {"opus", "sonnet", "haiku", "default"}
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class Resolved:
    backend: str
    model: str | None
    effort: str | None
    max_turns: int
    #: setting -> "session" | "spec" | "settings"
    source: dict[str, str] = field(default_factory=dict)


# --- the Settings layer (patched in tests) ----------------------------------------------

def settings_backend() -> str:
    from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider

    return ClaudeSettingsProvider.get_agent_backend() or CLAUDE_CODE


def settings_model(backend: str) -> str | None:
    from lightfall.ui.preferences.claude_settings import (
        ClaudeSettingsProvider,
        resolve_model_alias,
    )

    if backend == AGY:
        return ClaudeSettingsProvider.get_agy_model() or None
    return resolve_model_alias(ClaudeSettingsProvider.get_model()) or None


def settings_effort(backend: str) -> str | None:
    from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider

    value = (ClaudeSettingsProvider.get_agy_effort() if backend == AGY
             else ClaudeSettingsProvider.get_effort())
    return value or None


def settings_max_turns() -> int:
    from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider

    return int(ClaudeSettingsProvider.get_max_turns())


def backend_ready(backend: str) -> bool:
    """Whether *backend* can run here without further setup."""
    if backend == CLAUDE_CODE:
        return True
    if backend == AGY:
        try:
            from lightfall.agents.backends.agy import discover
            from lightfall.ui.preferences.claude_settings import ClaudeSettingsProvider

            return discover.find_agy(ClaudeSettingsProvider.get_agy_path()) is not None
        except Exception:  # noqa: BLE001 - discovery failure means not ready
            return False
    return False


# --- validity ----------------------------------------------------------------------------

def model_fits(backend: str, model: str) -> bool:
    """Coarse check that *model* names a model of *backend* (aliases included)."""
    m = model.strip().casefold()
    if not m:
        return False
    looks_claude = m in _CLAUDE_ALIASES or m.startswith("claude")
    return looks_claude if backend == CLAUDE_CODE else not looks_claude


def effort_fits(backend: str, model: str | None, effort: str) -> bool:
    if effort not in _EFFORT_LEVELS:
        return False
    if backend == CLAUDE_CODE and effort in ("xhigh", "max"):
        return "opus" in (model or "")
    return True


# --- resolution --------------------------------------------------------------------------

def resolve(spec: AgentSpec | None, *, model: str | None = None, effort: str | None = None,
            max_turns: int | None = None, backend: str | None = None) -> Resolved:
    """Resolve every session setting; keyword arguments are the per-session choices."""
    name = spec.name if spec is not None else "<no spec>"
    source: dict[str, str] = {}

    # Backend
    if backend:
        kind, source["backend"] = backend, "session"
    elif spec is not None and spec.backend:
        if backend_ready(spec.backend):
            kind, source["backend"] = spec.backend, "spec"
        else:
            logger.warning("agent '{}': spec backend '{}' is not available here; "
                           "using Settings -> Assistant", name, spec.backend)
            kind, source["backend"] = settings_backend(), "settings"
    else:
        kind, source["backend"] = settings_backend(), "settings"

    # Model
    if model:
        chosen_model, source["model"] = model, "session"
    elif spec is not None and spec.model and model_fits(kind, spec.model):
        chosen_model, source["model"] = spec.model, "spec"
    else:
        if spec is not None and spec.model:
            logger.warning("agent '{}': spec model '{}' does not fit backend '{}'; "
                           "using Settings -> Assistant", name, spec.model, kind)
        chosen_model, source["model"] = settings_model(kind), "settings"

    # Effort
    if effort:
        chosen_effort, source["effort"] = effort, "session"
    elif spec is not None and spec.effort and effort_fits(kind, chosen_model, spec.effort):
        chosen_effort, source["effort"] = spec.effort, "spec"
    else:
        if spec is not None and spec.effort:
            logger.warning("agent '{}': spec effort '{}' does not fit model '{}'; "
                           "using Settings -> Assistant", name, spec.effort, chosen_model)
        chosen_effort, source["effort"] = settings_effort(kind), "settings"

    # Max turns
    if max_turns:
        turns, source["max_turns"] = int(max_turns), "session"
    elif spec is not None and spec.max_turns:
        turns, source["max_turns"] = spec.max_turns, "spec"
    else:
        turns, source["max_turns"] = settings_max_turns(), "settings"

    return Resolved(kind, chosen_model, chosen_effort, turns, source)
