"""Logbook records for approved multi-step work: one entry when the user approves,
one when the approval ends. Call on the Qt main thread (the logbook client's thread).

Records are best effort: a logbook that is missing or failing never blocks or undoes
an approval, so both functions swallow and log their errors.
"""
from __future__ import annotations

from typing import Any

from lightfall.utils.logging import logger

TAGS = ["assistant", "approved-work"]


def _fmt(value: Any) -> str:
    return f"{value:.6g}" if isinstance(value, float) else str(value)


def approved_text(grant: Any, agent: str = "") -> str:
    """Markdown for the "approved" entry: who, what, the steps and the envelope."""
    view = grant.view or {}
    env = grant.envelope
    lines = [f"**{agent or view.get('agent') or 'The assistant'}** was approved to do "
             "this work without asking for each step."]
    if view.get("summary"):
        lines += ["", str(view["summary"])]
    if view.get("steps"):
        lines += ["", "Steps:"] + [f"{i}. {s}" for i, s in enumerate(view["steps"], 1)]
    lines += ["", "Approved envelope:"]
    now = {m["name"]: m.get("now") for m in view.get("motors") or []}
    for m in env.motors:
        was = f" (at {_fmt(now[m.name])} when approved)" if now.get(m.name) is not None else ""
        lines.append(f"- motor `{m.name}`: {_fmt(m.min)} to {_fmt(m.max)}, "
                     f"up to {m.max_moves} moves{was}")
    for s in env.settings:
        lines.append(f"- setting `{s.name}`: {s.describe()}, up to {s.max_sets} changes")
    for p in env.plans:
        lines.append(f"- plan `{p.plan_name}`: up to {p.max_runs} runs")
    lines.append(f"- time limit: {_fmt(env.max_minutes)} min")
    for warning in view.get("warnings") or []:
        lines.append(f"- warning shown: {warning}")
    return "\n".join(lines)


def ended_text(grant: Any) -> str:
    """Markdown for the "ended" entry: what was used and why it ended."""
    lines = [f"Used: {grant.usage_text()}"]
    for (kind, key), count in sorted(grant.used.items()):
        lines.append(f"- {kind} `{key}`: {count}")
    return "\n".join(lines)


def _write(title: str, content: str, client: Any = None, user_id: str | None = None) -> str | None:
    try:
        if client is None:
            from lightfall.logbook.client import LogbookClient

            client = LogbookClient.get_instance()
        if user_id is None:
            from lightfall.auth.session import SessionManager

            user = SessionManager.get_instance().current_user
            user_id = getattr(user, "username", None)
        if not user_id:
            logger.debug("work_records: no user, so no logbook entry for {!r}", title)
            return None
        entry_id = client.create_entry(client.get_or_create_logbook(user_id),
                                       title=title, tags=list(TAGS))
        client.add_fragment(entry_id, content=content)
        return entry_id
    except Exception as exc:  # noqa: BLE001 - records never break an approval
        logger.warning("work_records: could not write logbook entry {!r}: {}", title, exc)
        return None


def log_approved(grant: Any, agent: str = "", **where: Any) -> str | None:
    try:
        return _write(f"Assistant work approved: {grant.title}",
                      approved_text(grant, agent), **where)
    except Exception as exc:  # noqa: BLE001
        logger.warning("work_records: approved entry failed: {}", exc)
        return None


def log_ended(grant: Any, **where: Any) -> str | None:
    try:
        return _write(f"Assistant work ended: {grant.title}", ended_text(grant), **where)
    except Exception as exc:  # noqa: BLE001
        logger.warning("work_records: ended entry failed: {}", exc)
        return None
