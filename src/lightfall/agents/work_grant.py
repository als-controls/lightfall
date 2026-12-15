"""Approved envelopes for multi-step hardware work ("plan-then-approve").

The assistant proposes a procedure with an *envelope*: which motors may move and
within what absolute range, which device settings may change and to what, which
registered Bluesky plans may run, how many times, and for how long. The user
approves it once; the result is a :class:`Grant`. Every hardware call is then
checked against the grant before it runs: inside, it needs no card; outside, it
asks as usual.

Pure model, no Qt. The checks are the security boundary, so they are strict:
anything not positively inside the envelope is ``NotCovered``.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any

MAX_MINUTES = 120
#: Edge values count as inside (float noise from unit conversions).
_REL_TOL = 1e-9
_ABS_TOL = 1e-12


class EnvelopeError(ValueError):
    """A proposal's envelope is malformed; the message is for the assistant."""


def is_sensitive(name: str) -> bool:
    """Shutter/valve/HV-like device names: never covered by a grant."""
    from lightfall.acquire.plans.preview import SENSITIVE_NAME_RE

    return bool(SENSITIVE_NAME_RE.search(name or ""))


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise EnvelopeError(f"{what} must be a finite number, got {value!r}")
    return float(value)


def _count(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EnvelopeError(f"{what} is required and must be a whole number of at least 1")
    return value


def _name(raw: dict, key: str, what: str) -> str:
    name = raw.get(key)
    if not isinstance(name, str) or not name.strip():
        raise EnvelopeError(f"{what} needs a non-empty '{key}'")
    return name.strip()


def _only(raw: Any, allowed: set[str], what: str) -> dict:
    if not isinstance(raw, dict):
        raise EnvelopeError(f"{what} must be an object")
    extra = sorted(set(raw) - allowed)
    if extra:
        raise EnvelopeError(f"{what} has unknown field(s): {', '.join(extra)}")
    return raw


def _inside(value: float, lo: float, hi: float) -> bool:
    tol = max(_ABS_TOL, _REL_TOL * max(abs(lo), abs(hi), abs(value)))
    return lo - tol <= value <= hi + tol


def _same(allowed: Any, value: Any) -> bool:
    """``value`` is the allowed value: bools only match bools, numbers by value."""
    if isinstance(allowed, bool) or isinstance(value, bool):
        return isinstance(allowed, bool) and isinstance(value, bool) and allowed == value
    if isinstance(allowed, (int, float)) and isinstance(value, (int, float)):
        return math.isfinite(value) and _inside(float(value), float(allowed), float(allowed))
    return type(allowed) is type(value) and allowed == value


@dataclass(frozen=True)
class MotorBound:
    name: str
    min: float
    max: float
    max_moves: int


@dataclass(frozen=True)
class SettingBound:
    name: str
    max_sets: int
    values: tuple[Any, ...] | None = None  # exact allowed values, or
    min: float | None = None               # a numeric range
    max: float | None = None

    def allows(self, value: Any) -> bool:
        if self.values is not None:
            return any(_same(v, value) for v in self.values)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return math.isfinite(value) and _inside(float(value), self.min, self.max)

    def describe(self) -> str:
        if self.values is not None:
            return "one of " + ", ".join(repr(v) for v in self.values)
        return f"{self.min:g} to {self.max:g}"


@dataclass(frozen=True)
class PlanBound:
    plan_name: str
    max_runs: int


@dataclass(frozen=True)
class Envelope:
    motors: tuple[MotorBound, ...] = ()
    settings: tuple[SettingBound, ...] = ()
    plans: tuple[PlanBound, ...] = ()
    max_minutes: float = 30.0

    @classmethod
    def from_dict(cls, raw: Any) -> Envelope:
        """Parse an absolute envelope. Raises :class:`EnvelopeError`."""
        raw = _only(raw, {"motors", "settings", "plans", "max_minutes"}, "envelope")
        for key in ("motors", "settings", "plans"):
            if not isinstance(raw.get(key, []), list):
                raise EnvelopeError(f"envelope.{key} must be a list")

        motors = []
        for item in raw.get("motors", []):
            item = _only(item, {"name", "min", "max", "max_moves"}, "a motor bound")
            name = _name(item, "name", "a motor bound")
            lo = _number(item.get("min"), f"{name}.min")
            hi = _number(item.get("max"), f"{name}.max")
            if lo > hi:
                raise EnvelopeError(f"{name}: min {lo:g} is above max {hi:g}")
            motors.append(MotorBound(name, lo, hi, _count(item.get("max_moves"),
                                                          f"{name}.max_moves")))

        settings = []
        for item in raw.get("settings", []):
            item = _only(item, {"name", "values", "min", "max", "max_sets"}, "a setting bound")
            name = _name(item, "name", "a setting bound")
            max_sets = _count(item.get("max_sets"), f"{name}.max_sets")
            has_values = "values" in item
            has_range = "min" in item or "max" in item
            if has_values == has_range:
                raise EnvelopeError(f"{name}: give either 'values' or 'min' and 'max'")
            if has_values:
                values = item["values"]
                if not isinstance(values, list) or not values or not all(
                        isinstance(v, (str, int, float, bool)) for v in values):
                    raise EnvelopeError(f"{name}.values must be a non-empty list of "
                                        "numbers, strings or booleans")
                settings.append(SettingBound(name, max_sets, values=tuple(values)))
            else:
                lo = _number(item.get("min"), f"{name}.min")
                hi = _number(item.get("max"), f"{name}.max")
                if lo > hi:
                    raise EnvelopeError(f"{name}: min {lo:g} is above max {hi:g}")
                settings.append(SettingBound(name, max_sets, min=lo, max=hi))

        plans = []
        for item in raw.get("plans", []):
            item = _only(item, {"plan_name", "max_runs"}, "a plan bound")
            name = _name(item, "plan_name", "a plan bound")
            plans.append(PlanBound(name, _count(item.get("max_runs"), f"{name}.max_runs")))

        if not (motors or settings or plans):
            raise EnvelopeError("the envelope is empty: list the motors, settings or plans "
                                "the work needs")
        for kind, names in (("motor", [m.name for m in motors]),
                            ("setting", [s.name for s in settings]),
                            ("plan", [p.plan_name for p in plans])):
            dupes = sorted({n for n in names if names.count(n) > 1})
            if dupes:
                raise EnvelopeError(f"{kind} listed more than once: {', '.join(dupes)}")
        for name in [m.name for m in motors] + [s.name for s in settings]:
            if is_sensitive(name):
                raise EnvelopeError(
                    f"{name} looks like a shutter, valve or high-voltage device. Such "
                    "devices cannot be part of approved work; leave it out and each "
                    "action on it will ask the user on its own."
                )

        minutes = _number(raw.get("max_minutes"), "max_minutes")
        if not 1 <= minutes <= MAX_MINUTES:
            raise EnvelopeError(f"max_minutes must be between 1 and {MAX_MINUTES}")
        return cls(tuple(motors), tuple(settings), tuple(plans), minutes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "motors": [{"name": m.name, "min": m.min, "max": m.max, "max_moves": m.max_moves}
                       for m in self.motors],
            "settings": [
                {"name": s.name, "max_sets": s.max_sets,
                 **({"values": list(s.values)} if s.values is not None
                    else {"min": s.min, "max": s.max})}
                for s in self.settings
            ],
            "plans": [{"plan_name": p.plan_name, "max_runs": p.max_runs} for p in self.plans],
            "max_minutes": self.max_minutes,
        }


@dataclass(frozen=True)
class Covered:
    kind: str  # "move" | "set" | "plan"
    key: str   # device or plan name


@dataclass(frozen=True)
class NotCovered:
    reason: str


Decision = Covered | NotCovered


@dataclass
class Grant:
    """An approved envelope while it is in force."""

    envelope: Envelope
    title: str = ""
    started: float = field(default_factory=time.monotonic)
    used: dict[tuple[str, str], int] = field(default_factory=dict)
    ended: str | None = None  # why it ended; None while active
    view: dict[str, Any] = field(default_factory=dict)  # the approved card's content

    @property
    def deadline(self) -> float:
        return self.started + self.envelope.max_minutes * 60.0

    def seconds_left(self, now: float | None = None) -> float:
        return max(0.0, self.deadline - (time.monotonic() if now is None else now))

    def active(self, now: float | None = None) -> bool:
        """In force right now. An overdue grant ends here, whoever asks first."""
        if self.ended is None and self.seconds_left(now) <= 0:
            self.ended = "its time limit passed"
        return self.ended is None

    def end(self, reason: str) -> bool:
        """End the grant (first reason wins). True if this call ended it."""
        if self.ended is not None:
            return False
        self.ended = reason
        return True

    def _closed(self, now: float | None) -> NotCovered | None:
        if not self.active(now):
            return NotCovered(f"the approved work has ended ({self.ended})")
        return None

    def _left(self, kind: str, key: str, limit: int, what: str) -> NotCovered | None:
        if self.used.get((kind, key), 0) >= limit:
            return NotCovered(f"{key}: all {limit} approved {what} are used")
        return None

    # --- checks -----------------------------------------------------------

    def check_move(self, name: Any, position: Any, now: float | None = None) -> Decision:
        if closed := self._closed(now):
            return closed
        bound = next((m for m in self.envelope.motors if m.name == name), None)
        if bound is None:
            return NotCovered(f"{name} is not in the approved work")
        if isinstance(position, bool) or not isinstance(position, (int, float)) \
                or not math.isfinite(position):
            return NotCovered(f"{name}: target {position!r} is not a number")
        if not _inside(float(position), bound.min, bound.max):
            edge = (f"approved up to {bound.max:g}" if position > bound.max
                    else f"approved down to {bound.min:g}")
            return NotCovered(f"{name} target {float(position):g}, {edge}")
        return self._left("move", bound.name, bound.max_moves, "moves") \
            or Covered("move", bound.name)

    def check_set(self, name: Any, value: Any, now: float | None = None) -> Decision:
        if closed := self._closed(now):
            return closed
        bound = next((s for s in self.envelope.settings if s.name == name), None)
        if bound is None:
            return NotCovered(f"{name} is not in the approved work")
        if not bound.allows(value):
            return NotCovered(f"{name} value {value!r}, approved {bound.describe()}")
        return self._left("set", bound.name, bound.max_sets, "changes") \
            or Covered("set", bound.name)

    def plan_bound(self, plan_name: Any, now: float | None = None) -> Decision:
        """Whether ``plan_name`` may run at all (before the costly preview)."""
        if closed := self._closed(now):
            return closed
        bound = next((p for p in self.envelope.plans if p.plan_name == plan_name), None)
        if bound is None:
            return NotCovered(f"plan {plan_name} is not in the approved work")
        return self._left("plan", bound.plan_name, bound.max_runs, "runs") \
            or Covered("plan", bound.plan_name)

    def check_plan(self, plan_name: Any, preview: Any, now: float | None = None) -> Decision:
        """``preview`` is ``PlanPreview.to_dict()`` for the exact plan about to run."""
        decision = self.plan_bound(plan_name, now)
        if isinstance(decision, NotCovered):
            return decision
        if not isinstance(preview, dict):
            return NotCovered(f"plan {plan_name} could not be previewed")
        if preview.get("error"):
            return NotCovered(f"plan {plan_name} failed its preview: {preview['error']}")
        if preview.get("truncated"):
            return NotCovered(f"plan {plan_name} is too long to preview in full")
        moves = preview.get("moves")
        if not isinstance(moves, list):
            return NotCovered(f"plan {plan_name} could not be previewed")
        for move in moves:
            if not isinstance(move, dict):
                return NotCovered(f"plan {plan_name} could not be previewed")
            device = move.get("device")
            if move.get("violation_count") or move.get("violations"):
                return NotCovered(f"plan {plan_name} would drive {device} past its limits")
            if is_sensitive(str(device)):
                return NotCovered(f"plan {plan_name} drives {device}, which always asks")
            bound = next((m for m in self.envelope.motors if m.name == device), None)
            if bound is None:
                return NotCovered(f"plan {plan_name} moves {device}, which is not in the "
                                  "approved work")
            rng = move.get("target_range")
            if (not isinstance(rng, (list, tuple)) or len(rng) != 2
                    or any(isinstance(v, bool) or not isinstance(v, (int, float))
                           or not math.isfinite(v) for v in rng)):
                return NotCovered(f"plan {plan_name}: targets for {device} are not numeric")
            lo, hi = float(min(rng)), float(max(rng))
            if not (_inside(lo, bound.min, bound.max) and _inside(hi, bound.min, bound.max)):
                return NotCovered(
                    f"plan {plan_name} moves {device} over {lo:g} to {hi:g}, approved "
                    f"{bound.min:g} to {bound.max:g}"
                )
        return decision

    def consume(self, covered: Covered) -> None:
        key = (covered.kind, covered.key)
        self.used[key] = self.used.get(key, 0) + 1

    # --- display ----------------------------------------------------------

    def usage_text(self, now: float | None = None) -> str:
        parts = []
        moves = sum(n for (k, _), n in self.used.items() if k == "move")
        if self.envelope.motors:
            parts.append(f"{moves} of {sum(m.max_moves for m in self.envelope.motors)} moves")
        sets = sum(n for (k, _), n in self.used.items() if k == "set")
        if self.envelope.settings:
            parts.append(f"{sets} of {sum(s.max_sets for s in self.envelope.settings)} changes")
        runs = sum(n for (k, _), n in self.used.items() if k == "plan")
        if self.envelope.plans:
            parts.append(f"{runs} of {sum(p.max_runs for p in self.envelope.plans)} runs")
        text = ", ".join(parts)
        if self.active(now):
            left = self.seconds_left(now)
            when = f"{math.ceil(left / 60):d} min left" if left >= 60 else f"{int(left)} s left"
            return f"{text}, {when}"
        return f"{text}. Ended: {self.ended}"
