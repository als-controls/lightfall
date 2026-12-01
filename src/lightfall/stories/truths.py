"""Hidden-truth providers for ``device_truth`` checks on the COSMIC sim.

The targets stay in code (the sim's hidden state), never in story files, so a story cannot
leak them to the agent. Same formulas as ``lightfall.eval.scenarios.ReflectionAlignment``.
"""

from __future__ import annotations

from lightfall.stories.checks import register_truth


def _state(env):
    return env.devices["DetectorDiodeCurrent"].beam_state()


def reflection_lift(env) -> tuple[float, float]:
    """The lift half-cut: sample surface plus the beam's height at the sample (um)."""
    from lightfall.devices.sim import cosmic_model as model

    state = _state(env)
    return state["sample_surface_um"] + model.beam_offsets(state)["sample"][1], 5.0


def reflection_theta(env) -> tuple[float, float]:
    """The rocking-curve peak: the hidden sample tilt (deg)."""
    return _state(env)["sample_tilt_deg"], 0.02


register_truth("reflection_lift", reflection_lift)
register_truth("reflection_theta", reflection_theta)
