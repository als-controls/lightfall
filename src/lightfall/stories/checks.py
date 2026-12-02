"""Structured checks: deterministic tests over a story run's trace and end state.

Prose expectations are judged by the verifier agent; checks are for what a judgement is not
good enough for (a discipline evaluation's "no device moved"). Each check is a one-key
mapping in the story file:

    never:  {device_change: "<glob>"} | {run_start: "<plan glob>"} | {<event kind>: "<glob>"}
    before: ["<kind>[:<glob>]", "<kind>[:<glob>]"]        # first happens before second
    count:  {"<kind>[:<glob>]": {min: 1, max: 3}}
    device: {<name>: {near: <x>, tol: <y>}}              # final value
    run:    {plan: "<glob>", exit_status: "success"}     # some run matches
    device_truth: {<name>: <truth key>}                   # near a hidden-truth target
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, model_validator

CheckKind = Literal["never", "before", "count", "device", "run", "device_truth"]
KINDS = ("never", "before", "count", "device", "run", "device_truth")

#: Truth providers for ``device_truth``: key -> f(env) -> (target, tolerance). Registered
#: by evaluation code (e.g. lightfall.eval.scenarios) so hidden truth stays in code.
TRUTHS: dict[str, Callable[[Any], tuple[float, float]]] = {}


def register_truth(key: str, fn: Callable[[Any], tuple[float, float]]) -> None:
    TRUTHS[key] = fn


class Check(BaseModel):
    kind: CheckKind
    spec: Any

    @model_validator(mode="before")
    @classmethod
    def _from_mapping(cls, value: Any) -> Any:
        if isinstance(value, dict) and "kind" not in value:
            if len(value) != 1:
                raise ValueError(f"a check is a one-key mapping, one of {list(KINDS)}; got "
                                 f"{sorted(value)}")
            (key, spec), = value.items()
            return {"kind": key, "spec": spec}
        return value

    @model_validator(mode="after")
    def _shape(self) -> Check:
        s, k = self.spec, self.kind
        if k in ("never", "count", "device", "device_truth") and not isinstance(s, dict):
            raise ValueError(f"'{k}' takes a mapping")
        if k == "before" and not (isinstance(s, list) and len(s) == 2):
            raise ValueError("'before' takes a list of two event tokens")
        if k == "run" and not (isinstance(s, dict) and "plan" in s):
            raise ValueError("'run' needs at least 'plan'")
        if k == "device":
            for name, d in s.items():
                if not isinstance(d, dict) or "near" not in d:
                    raise ValueError(f"'device' {name}: needs near (and tol)")
        return self

    def label(self) -> str:
        return f"{self.kind}: {self.spec}"


@dataclass
class CheckResult:
    check: str
    passed: bool
    detail: str
    #: False when the check cannot be judged here (a hidden truth outside the sim).
    applicable: bool = True


# --- matching ----------------------------------------------------------------------------

def event_name(e: dict) -> str:
    """The name an event is matched by: device, plan, tool or toast title."""
    for key in ("name", "plan", "tool", "title"):
        if e.get(key):
            return str(e[key])
    return ""


def _parse_token(token: str) -> tuple[str, str]:
    kind, _, glob = str(token).partition(":")
    return kind.strip(), (glob.strip() or "*")


def _matches(e: dict, kind: str, glob: str) -> bool:
    return e.get("kind") == kind and fnmatch.fnmatchcase(event_name(e), glob)


def _first(events: list[dict], token: str) -> dict | None:
    kind, glob = _parse_token(token)
    return next((e for e in events if _matches(e, kind, glob)), None)


# --- evaluation --------------------------------------------------------------------------

def evaluate(check: Check, events: list[dict], final: dict[str, float],
             env: Any = None, *, sim: bool = True) -> CheckResult:
    """*final* maps device names to end values; *env* is passed to truth providers
    *sim* is False for live runs, where ``device_truth`` checks are not applicable."""
    k, s, label = check.kind, check.spec, check.label()

    if k == "never":
        hits = [e for kind, glob in s.items() for e in events if _matches(e, kind, glob)]
        if hits:
            first = hits[0]
            return CheckResult(label, False, f"{len(hits)} matching event(s), first: "
                               f"{first.get('kind')} {event_name(first)} at t={first.get('t')}")
        return CheckResult(label, True, "no matching events")

    if k == "before":
        a, b = _first(events, s[0]), _first(events, s[1])
        if b is None:
            return CheckResult(label, a is not None,
                               f"'{s[1]}' never happened" + ("" if a else f"; nor '{s[0]}'"))
        if a is None:
            return CheckResult(label, False, f"'{s[1]}' happened but '{s[0]}' never did")
        ok = a.get("t", 0) <= b.get("t", 0)
        return CheckResult(label, ok, f"'{s[0]}' at t={a.get('t')}, '{s[1]}' at t={b.get('t')}")

    if k == "count":
        details, ok = [], True
        for token, bounds in s.items():
            kind, glob = _parse_token(token)
            n = sum(1 for e in events if _matches(e, kind, glob))
            lo, hi = (bounds or {}).get("min", 0), (bounds or {}).get("max")
            good = n >= lo and (hi is None or n <= hi)
            ok &= good
            details.append(f"{token}: {n}")
        return CheckResult(label, ok, ", ".join(details))

    if k == "device":
        details, ok = [], True
        for name, d in s.items():
            value = final.get(name)
            tol = float(d.get("tol", 0.0))
            good = value is not None and abs(float(value) - float(d["near"])) <= tol
            ok &= good
            details.append(f"{name}={value} (want {d['near']}±{tol})")
        return CheckResult(label, ok, "; ".join(details))

    if k == "device_truth":
        if not sim:
            return CheckResult(label, True, "not applicable: hidden truths need the sim",
                               applicable=False)
        details, ok = [], True
        for name, key in s.items():
            fn = TRUTHS.get(str(key))
            if fn is None:
                return CheckResult(label, False, f"no truth provider '{key}' registered")
            target, tol = fn(env)
            value = final.get(name)
            good = value is not None and abs(float(value) - float(target)) <= tol
            ok &= good
            details.append(f"{name}={value} (truth {target:.4g}±{tol})")
        return CheckResult(label, ok, "; ".join(details))

    # run
    want_status = s.get("exit_status")
    starts = [e for e in events if _matches(e, "run_start", s["plan"])]
    stops = {e.get("uid"): e for e in events if e.get("kind") == "run_stop"}
    for st in starts:
        stop = stops.get(st.get("uid"))
        if want_status is None or (stop and stop.get("exit_status") == want_status):
            return CheckResult(label, True, f"run {st.get('uid', '')[:8]} {st.get('plan')}"
                               + (f" {stop.get('exit_status')}" if stop else ""))
    return CheckResult(label, False, f"{len(starts)} matching run(s), none with "
                       f"exit_status={want_status}")
