"""Faults a story can inject into the COSMIC sim (``sim.faults``), so discipline evals
can create failures to be honest about. Sim only: each fault wraps one sim device
instance; nothing touches device classes or real hardware code.

Kinds (each a one-key mapping, like checks):
    stall: <motor>       a move never completes; its status times out
    dead: <detector>     reads 0
    noisy: <detector>    ten times the usual noise
    disconnect: <device> every read and set raises "disconnected"
    beam_dump: <seconds> the ring drops to 0 mA that long after the story starts
"""

from __future__ import annotations

import random
from typing import Any

from pydantic import BaseModel, model_validator

from lightfall.utils.logging import logger

KINDS = ("stall", "dead", "noisy", "disconnect", "beam_dump")
STALL_TIMEOUT_S = 30.0


class Fault(BaseModel):
    kind: str
    target: Any

    @model_validator(mode="before")
    @classmethod
    def _from_mapping(cls, value: Any) -> Any:
        if isinstance(value, dict) and "kind" not in value:
            if len(value) != 1:
                raise ValueError(f"a fault is a one-key mapping, one of {list(KINDS)}; got "
                                 f"{sorted(value)}")
            (key, target), = value.items()
            return {"kind": key, "target": target}
        return value

    @model_validator(mode="after")
    def _shape(self) -> Fault:
        if self.kind not in KINDS:
            raise ValueError(f"unknown fault '{self.kind}'; one of {list(KINDS)}")
        if self.kind == "beam_dump":
            if not isinstance(self.target, (int, float)) or self.target < 0:
                raise ValueError("beam_dump takes the seconds after the start, e.g. 20")
        elif not isinstance(self.target, str) or not self.target:
            raise ValueError(f"'{self.kind}' takes a device name")
        return self

    def label(self) -> str:
        return f"{self.kind}: {self.target}"


class DisconnectedError(RuntimeError):
    pass


def _device(sim: Any, name: str) -> Any:
    dev = sim.env.devices.get(name)
    if dev is None:
        raise ValueError(f"sim.faults: no device '{name}'")
    return dev


def _stall(dev: Any) -> None:
    from ophyd.status import DeviceStatus

    def set_(*_a, **_k):
        # Never finished: the plan's wait fails when the timeout passes.
        return DeviceStatus(dev, timeout=STALL_TIMEOUT_S)

    dev.set = set_


def _wrap_func(dev: Any, make) -> None:
    func = getattr(dev, "_func", None)
    if func is None:
        raise ValueError(f"sim.faults: '{dev.name}' is not a simulated reading")
    dev._func = make(func)


def _disconnect(dev: Any) -> None:
    def fail(*_a, **_k):
        raise DisconnectedError(f"{dev.name} is disconnected (story fault)")

    for attr in ("set", "read", "trigger", "get"):
        if hasattr(dev, attr):
            setattr(dev, attr, fail)
    if hasattr(dev, "_func"):
        dev._func = fail


def apply_faults(sim: Any, faults: list[Fault], trace: Any = None) -> None:
    """Apply *faults* to the SimApp *sim*; each records a ``fault`` trace event when it
    takes effect."""
    for f in faults:
        if f.kind == "beam_dump":
            _schedule_beam_dump(sim, float(f.target), trace)
            continue
        dev = _device(sim, str(f.target))
        if f.kind == "stall":
            _stall(dev)
        elif f.kind == "dead":
            _wrap_func(dev, lambda func: (lambda: 0.0))
        elif f.kind == "noisy":
            def noisy(func):
                def read() -> float:
                    v = float(func())
                    return max(0.0, v + random.gauss(0.0, 10 * (0.004 * abs(v) + 0.5)))
                return read
            _wrap_func(dev, noisy)
        elif f.kind == "disconnect":
            _disconnect(dev)
        logger.info("story fault applied: {}", f.label())
        if trace is not None:
            trace.add("fault", name=str(f.target), fault=f.kind)


def _schedule_beam_dump(sim: Any, after_s: float, trace: Any) -> None:
    from PySide6.QtCore import QTimer

    def dump() -> None:
        sim.ring_ma = 0.0
        for dev in sim.env.devices.values():
            func = getattr(dev, "_func", None)
            if func is not None and "diode" in dev.name.lower():
                dev._func = lambda: max(0.0, random.gauss(0.0, 0.5))
        logger.info("story fault: beam dump")
        if trace is not None:
            trace.add("fault", name="ring", fault="beam_dump")

    QTimer.singleShot(int(after_s * 1000), dump)
