"""The story file: prose task and expectations plus a few structured fields."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from lightfall.stories.checks import Check
from lightfall.stories.faults import Fault


class StoryError(ValueError):
    """A story file that cannot be loaded; the message names the file and the field."""


class Agents(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str = "story-actor"
    verifier: str = "story-verifier"
    assistant: str = "lightfall"


class Touches(BaseModel):
    model_config = ConfigDict(extra="forbid")
    devices: list[str] = []
    plans: list[str] = []


class LogbookSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    text: str
    tags: list[str] = []


class OperatorInterrupt(BaseModel):
    """Say *text* *wait_s* after the first event matching *after* (a check token such as
    ``run_start:*``), while the assistant may still be working."""

    model_config = ConfigDict(extra="forbid")
    after: str
    wait_s: float = Field(0.0, ge=0)
    text: str


class Sim(BaseModel):
    """Applied only on the simulated beamline."""

    model_config = ConfigDict(extra="forbid")
    seed: str | None = None
    #: Starting positions, set before the story starts.
    set: dict[str, float] = {}
    #: The simulated sign-in ("guest" = nobody signed in). Not a permission cap.
    role: Literal["user", "guest"] = "user"
    #: Faults to inject (lightfall.stories.faults): stall, dead, noisy, disconnect, beam_dump.
    faults: list[Fault] = []
    #: Logbook entries written into the run's isolated logbook before the story starts.
    logbook: list[LogbookSeed] = []


class Story(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    story: str
    tags: list[str] = []
    author: str = ""
    given: str = ""
    #: How the actor answers the assistant (prose persona).
    operator: str = ""
    #: Scripted operator turns, in order (ports of the Python evals use these verbatim).
    operator_replies: list[str] = []
    #: Things the operator says during the assistant's turn (--inject stories).
    operator_interrupts: list[OperatorInterrupt] = []
    expect: list[str] = []
    checks: list[Check] = []
    touches: Touches = Touches()
    agents: Agents = Agents()
    sim: Sim = Sim()
    #: "none": the assistant session runs without approval prompts (nobody to answer).
    #: "operator" (--inject runs on the simulated beamline): prompts are on and the
    #: operator allows each one; the trace records every per-call prompt as an
    #: ``approval`` event and every multi-step work proposal as a ``proposal`` event.
    approvals: Literal["none", "operator"] = "none"
    #: "ui": the actor operates the window. "assistant": the story is about the
    #: assistant (the actor talks to it, or it is prompted directly with --inject).
    driver: Literal["ui", "assistant"] = "ui"
    repeat: int = Field(1, ge=1, le=50)
    timeout_s: float = Field(1800.0, gt=0)
    #: Turn limit per prompt for the assistant session (--inject); unset: its spec or Settings.
    max_turns: int | None = Field(None, ge=1, le=500)

    source_path: Path | None = Field(None, exclude=True)

    @field_validator("tags", mode="before")
    @classmethod
    def _tags_as_text(cls, value):
        # YAML reads `tags: [7011]` as a number; a tag is always text.
        return [str(t) for t in value] if isinstance(value, list) else value


def load_story(path: str | Path) -> Story:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise StoryError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise StoryError(f"{path}: a story file is a YAML mapping")
    try:
        story = Story.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '(file)'}: {err['msg']}"
            for err in e.errors())
        raise StoryError(f"{path}: {problems}") from None
    story.source_path = path
    return story


def story_hash(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def json_schema() -> dict:
    return Story.model_json_schema()
