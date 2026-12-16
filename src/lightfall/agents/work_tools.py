"""The ``lightfall_propose_work`` tool: one approval for a multi-step hardware procedure.

The assistant describes the procedure and an *envelope* (which motors may move and in
what range, which settings may change, which registered plans may run, how many times
and for how long). Lightfall checks the envelope against the devices, shows the user one
card, and on approval puts a :class:`~lightfall.agents.work_grant.Grant` in force on the
session's permission manager. Calls inside the envelope then run without a card; every
other call asks as usual. See ``lightfall.agents.work_grant`` for the checks.

The handler runs on the agent worker's asyncio loop; devices are read on the Qt main
thread (injectable as ``inspect`` so tests need no Qt main loop).
"""
from __future__ import annotations

import asyncio
import functools
import unicodedata
from collections.abc import Callable
from typing import Any

from lightfall.agents.tooling import tool_id
from lightfall.agents.work_grant import Envelope, EnvelopeError, Grant, is_sensitive
from lightfall.plugins.agents._mcp_helpers import mcp_error, mcp_result
from lightfall.utils.logging import logger

try:
    from lightfall.claude._internal.threading import run_on_main_thread
except ImportError:  # pragma: no cover - SDK-optional / headless environments
    def run_on_main_thread(func: Callable[..., Any], *args: Any) -> Any:
        return func(*args)


SERVER = "work"
TOOL_NAME = "lightfall_propose_work"
WORK_ALLOWED_TOOLS = [tool_id(SERVER, TOOL_NAME)]

MAX_STEPS = 30
#: A range edge closer to a soft limit than this fraction of the limit span gets a warning.
NEAR_LIMIT_FRACTION = 0.05
MANY_MOVES = 50

_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _plain(value: object, limit: int = 400) -> str:
    """``value`` as one line of text without control, format or separator characters."""
    text = "".join(c for c in str(value) if unicodedata.category(c) not in _UNSAFE_CATEGORIES)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fmt(value: Any) -> str:
    return f"{value:.6g}" if isinstance(value, float) else str(value)


def default_denial(plans: bool) -> str | None:
    """Why this session may not have this work approved at all, or None."""
    from lightfall.auth.engine_guard import agent_denial

    return agent_denial("DEVICE_CONTROL") or (agent_denial() if plans else None)


def _motor_range(item: dict, position: float) -> dict:
    """A motor item with ``around_current`` resolved to absolute ``min``/``max``."""
    item = dict(item)
    name = item.get("name")
    if "around_current" not in item:
        return item
    if "min" in item or "max" in item:
        raise EnvelopeError(f"{name}: give either 'min' and 'max' or 'around_current'")
    around = item.pop("around_current")
    if not isinstance(around, dict) or set(around) != {"minus", "plus"}:
        raise EnvelopeError(f"{name}.around_current needs exactly 'minus' and 'plus'")
    for key in ("minus", "plus"):
        value = around[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise EnvelopeError(f"{name}.around_current.{key} must be a number of at least 0")
    item["min"] = position - float(around["minus"])
    item["max"] = position + float(around["plus"])
    return item


def inspect_envelope(raw: Any, catalog: Any = None, registry: Any = None) -> dict[str, Any]:
    """Check a proposed envelope against the devices and plans; build the card's view.

    Returns ``{"error": message}`` or ``{"envelope": absolute envelope dict, "motors":
    rows, "settings": rows, "plans": rows, "warnings": [...]}``. Never raises: this runs
    on the Qt main thread and the message is for the assistant.
    """
    try:
        return _inspect(raw, catalog, registry)
    except EnvelopeError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("work_tools: envelope inspection failed: {}", exc)
        return {"error": f"The envelope could not be checked: {exc}"}


def _device(catalog: Any, name: Any, what: str) -> Any:
    if not isinstance(name, str) or not name.strip():
        raise EnvelopeError(f"a {what} bound needs a non-empty 'name'")
    if is_sensitive(name):
        raise EnvelopeError(
            f"{name} looks like a shutter, valve or high-voltage device. Such devices "
            "cannot be part of approved work; leave it out and each action on it will "
            "ask the user on its own.")
    info = catalog.get_device_by_name(name)
    if info is None:
        raise EnvelopeError(f"{what} '{name}' is not in the device catalog")
    obj = getattr(info, "ophyd_device", None)
    if obj is None:
        raise EnvelopeError(f"{what} '{name}' has no hardware connection")
    return obj


def _inspect(raw: Any, catalog: Any, registry: Any) -> dict[str, Any]:
    from lightfall.acquire.plans.preview import _limits, _position, _safe

    if not isinstance(raw, dict):
        raise EnvelopeError("envelope must be an object")
    for key in ("motors", "settings", "plans"):
        if not isinstance(raw.get(key, []), list) or not all(
                isinstance(i, dict) for i in raw.get(key, [])):
            raise EnvelopeError(f"envelope.{key} must be a list of objects")
    if catalog is None:
        from lightfall.devices import DeviceCatalog

        catalog = DeviceCatalog.get_instance()
    if registry is None:
        from lightfall.acquire.plans.registry import get_registry

        registry = get_registry()
    if (raw.get("motors") or raw.get("settings")) and not catalog.is_connected:
        raise EnvelopeError("the device catalog is not connected")

    warnings: list[str] = []
    read: dict[str, tuple[float, tuple[float, float] | None]] = {}
    motors = []
    for item in raw.get("motors", []):
        name = item.get("name")
        obj = _device(catalog, name, "motor")
        position = _position(obj)
        if position is None:
            raise EnvelopeError(f"motor '{name}': the current position cannot be read")
        read[name] = (position, _limits(obj))
        motors.append(_motor_range(item, position))

    # The strict parse: shapes, counters, duplicates, time limit.
    envelope = Envelope.from_dict({**raw, "motors": motors})

    motor_rows = []
    for bound in envelope.motors:
        position, limits = read[bound.name]
        if limits is not None:
            if bound.min < limits[0] or bound.max > limits[1]:
                raise EnvelopeError(
                    f"{bound.name}: range {_fmt(bound.min)} to {_fmt(bound.max)} is outside "
                    f"its limits {_fmt(limits[0])} to {_fmt(limits[1])}; ask for a range "
                    "inside the limits")
            span = limits[1] - limits[0]
            margin = min(bound.min - limits[0], limits[1] - bound.max)
            if margin < NEAR_LIMIT_FRACTION * span:
                warnings.append(f"{bound.name}: the range comes close to a limit")
        else:
            warnings.append(f"{bound.name} reports no soft limits")
        travel = max(abs(bound.min - position), abs(bound.max - position))
        if limits is not None and travel > 0.5 * (limits[1] - limits[0]):
            warnings.append(f"{bound.name}: may travel {_fmt(travel)}, more than half "
                            "its limit span")
        if bound.max_moves > MANY_MOVES:
            warnings.append(f"{bound.name}: up to {bound.max_moves} moves")
        motor_rows.append({
            "name": bound.name, "now": position, "min": bound.min, "max": bound.max,
            "limits": list(limits) if limits else None, "max_travel": travel,
            "max_moves": bound.max_moves,
        })

    setting_rows = []
    for bound in envelope.settings:
        obj = _device(catalog, bound.name, "setting")
        if not hasattr(obj, "set"):
            raise EnvelopeError(f"setting '{bound.name}' cannot be set")
        now = _safe(obj.get) if hasattr(obj, "get") else None
        setting_rows.append({
            "name": bound.name, "now": None if now is None else _plain(now, 60),
            "allowed": bound.describe(), "max_sets": bound.max_sets,
        })

    plan_rows = []
    for bound in envelope.plans:
        if registry.get_plan(bound.plan_name) is None:
            raise EnvelopeError(
                f"plan '{bound.plan_name}' is not registered; registered plans: "
                f"{', '.join(registry.plan_names)}")
        plan_rows.append({"plan_name": bound.plan_name, "max_runs": bound.max_runs})
    if envelope.plans and not envelope.motors:
        warnings.append("No motors are listed, so only plans that move nothing are covered")

    return {"envelope": envelope.to_dict(), "motors": motor_rows, "settings": setting_rows,
            "plans": plan_rows, "warnings": warnings}


_DESCRIPTION = (
    "Ask the user to approve a multi-step hardware procedure once, instead of once per "
    "call. Use it when the work needs three or more motor moves, setting changes or plan "
    "runs, or a loop. Give the steps in plain words and an envelope: the narrowest motor "
    "ranges, setting values and registered plans the work needs, with how many of each "
    "and a time limit. The user sees one card. If they approve, lightfall_move_motor, "
    "lightfall_set_device and lightfall_run_plan calls inside the envelope run without "
    "asking; anything outside it, and every other tool, still asks. The approval ends "
    "when this turn ends, when the user revokes it or stops you, when a covered step "
    "fails, or at the time limit. Shutters, valves and high-voltage devices cannot be "
    "included. Base ranges on values you have read, not guessed. For one or two actions, "
    "just call the tool and let it ask."
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short name of the work."},
        "summary": {"type": "string",
                    "description": "One or two sentences: what this achieves and why."},
        "steps": {"type": "array", "items": {"type": "string"},
                  "description": "The procedure, one plain sentence per step."},
        "envelope": {
            "type": "object",
            "properties": {
                "motors": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "min": {"type": "number", "description": "Lowest absolute target."},
                        "max": {"type": "number", "description": "Highest absolute target."},
                        "around_current": {
                            "type": "object",
                            "description": "Instead of min/max: a range around the "
                                           "position now; fixed to absolute numbers "
                                           "when the user approves.",
                            "properties": {"minus": {"type": "number"},
                                           "plus": {"type": "number"}},
                            "required": ["minus", "plus"],
                        },
                        "max_moves": {"type": "integer",
                                      "description": "Most lightfall_move_motor calls."},
                    },
                    "required": ["name", "max_moves"],
                }},
                "settings": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "values": {"type": "array",
                                   "description": "The exact values allowed; or give "
                                                  "min and max for a numeric range."},
                        "min": {"type": "number"},
                        "max": {"type": "number"},
                        "max_sets": {"type": "integer",
                                     "description": "Most lightfall_set_device calls."},
                    },
                    "required": ["name", "max_sets"],
                }},
                "plans": {"type": "array", "items": {
                    "type": "object",
                    "description": "A registered plan. Each run is simulated first and "
                                   "is covered only if every motor it moves is listed "
                                   "under motors and stays inside that range.",
                    "properties": {"plan_name": {"type": "string"},
                                   "max_runs": {"type": "integer"}},
                    "required": ["plan_name", "max_runs"],
                }},
                "max_minutes": {"type": "number",
                                "description": "Time limit for the approval, 1 to 120."},
            },
            "required": ["max_minutes"],
        },
    },
    "required": ["title", "summary", "steps", "envelope"],
}


def _make_tools(*, permission_manager, agent_name, inspect, denial):
    from lightfall.agents.tooling import tool

    def _refuse(title: str, outcome: str, message: str) -> dict[str, Any]:
        logger.info("work_tools: proposal {!r} by agent {}: {}", title, agent_name(), outcome)
        return mcp_error(message)

    @tool(name=TOOL_NAME, description=_DESCRIPTION, input_schema=_SCHEMA)
    async def propose_work(args: dict) -> dict[str, Any]:
        title = _plain(args.get("title") or "", 120).strip()
        try:
            if permission_manager is None:
                return _refuse(title, "no approval UI",
                               "Not approved: this session cannot ask the user.")
            envelope = args.get("envelope")
            has_plans = isinstance(envelope, dict) and bool(envelope.get("plans"))
            if denied := denial(has_plans):
                return _refuse(title, "denied", denied)
            summary = _plain(args.get("summary") or "", 600).strip()
            steps = args.get("steps")
            if not title or not summary:
                return _refuse(title, "invalid", "Not shown: give a title and a summary.")
            if (not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS
                    or not all(isinstance(s, str) and s.strip() for s in steps)):
                return _refuse(title, "invalid",
                               f"Not shown: steps must be 1 to {MAX_STEPS} plain sentences.")
            found = await asyncio.to_thread(inspect, envelope)
            if found.get("error"):
                return _refuse(title, "invalid", f"Not shown to the user: {found['error']}. "
                               "Fix the proposal and call lightfall_propose_work again.")
            view = {**found, "title": title, "summary": summary,
                    "steps": [_plain(s).strip() for s in steps], "agent": agent_name()}
            approved, reason = await permission_manager.request_work_approval(view)
            if not approved:
                reason = _plain(reason or "").strip() or "the user declined"
                return _refuse(title, "declined", (
                    f"Not approved: {reason}. Nothing was approved; hardware calls ask one "
                    "at a time as usual. If the user gave a reason, adjust and propose "
                    "again, or ask them what they would prefer."))
            grant = Grant(Envelope.from_dict(found["envelope"]), title=title, view=view)
            permission_manager.set_grant(grant)
            logger.info("work_tools: proposal {!r} by agent {}: approved", title, agent_name())
            return mcp_result({
                "approved": True,
                "envelope": found["envelope"],
                "note": ("Calls inside this envelope now run without asking. Calls outside "
                         "it ask the user and do not widen it. The approval ends with this "
                         "turn, at the time limit, if a covered step fails, or when the "
                         "user revokes it."),
            })
        except Exception as exc:  # noqa: BLE001
            logger.error("work_tools.propose_work failed: {}: {}", type(exc).__name__, exc)
            return mcp_error(f"lightfall_propose_work error: {exc}")

    return [propose_work]


def create_work_tools_server(
    *,
    permission_manager: Any,
    agent_name: Callable[[], str],
    inspect: Callable[[Any], dict[str, Any]] | None = None,
    denial: Callable[[bool], str | None] = default_denial,
):
    """The always-on ``work`` ToolServer for a session.

    Without a ``permission_manager`` every proposal is refused. ``inspect`` returns
    :func:`inspect_envelope`'s result; by default it runs on the Qt main thread.
    """
    from lightfall.agents.tooling import ToolServer, as_tool_spec

    if inspect is None:
        inspect = functools.partial(run_on_main_thread, inspect_envelope)
    tools = _make_tools(permission_manager=permission_manager, agent_name=agent_name,
                        inspect=inspect, denial=denial)
    return ToolServer(name=SERVER, version="1.0.0", tools=tuple(as_tool_spec(t) for t in tools))


__all__ = ["WORK_ALLOWED_TOOLS", "create_work_tools_server", "inspect_envelope"]
