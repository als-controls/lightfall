"""json_schema() matches the Claude SDK's wire schema for every input form."""
from __future__ import annotations

from typing import Annotated, NotRequired, Required, TypedDict

import pytest

from lightfall.agents.tooling import ToolSpec, json_schema


class _TD(TypedDict):
    motor: Annotated[str, "Motor name"]
    position: float
    tags: NotRequired[list[str]]


class _Inner(TypedDict):
    x: float
    y: float


class _Partial(TypedDict, total=False):
    name: Required[str]
    note: str


class _Nested(TypedDict):
    origin: _Inner
    points: list[_Inner]


async def _h(args):
    return {"content": []}


CASES = [
    {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
    {"text": str, "n": int, "x": float, "ok": bool, "xs": list[int], "d": dict, "opt": str | None},
    {"either": int | str},
    _TD,
    _Partial,  # Required[] inside total=False
    _Nested,  # TypedDict nested in a TypedDict and in a list
    {"xs": list, "pairs": list[list[int]]},  # bare list, list of lists
    "not-a-schema",
]


@pytest.mark.parametrize("schema", CASES, ids=range(len(CASES)))
def test_json_schema_matches_sdk(schema):
    from claude_agent_sdk import _build_input_schema

    from lightfall.agents.backends.claude_code.tools import to_sdk_tool

    spec = ToolSpec("t", "T", schema, _h)
    assert json_schema(spec) == _build_input_schema(to_sdk_tool(spec))


# Class-syntax TypedDicts above have string annotations (PEP 563, see the import
# at the top), so their ``__required_keys__`` cannot see Required/NotRequired.
# The functional form evaluates its field types eagerly, so it exercises the
# other path: the markers are visible to ``__required_keys__`` as well. (UP013 is
# silenced because class syntax would turn them back into string annotations.)
_Eager = TypedDict("_Eager", {"motor": str, "tags": NotRequired[list[str]]})  # noqa: UP013
_EagerPartial = TypedDict(  # noqa: UP013
    "_EagerPartial", {"name": Required[str], "note": str}, total=False
)


@pytest.mark.parametrize(
    ("schema", "required"),
    [
        (_TD, ["motor", "position"]),  # NotRequired[] drops tags
        (_Partial, ["name"]),  # Required[] inside total=False keeps only name
        (_Eager, ["motor"]),
        (_EagerPartial, ["name"]),
        (_Nested, ["origin", "points"]),
    ],
    ids=["td", "partial", "eager", "eager-partial", "nested"],
)
def test_typeddict_required_fields(schema, required):
    """Required/NotRequired decide the ``required`` list, string annotations or not."""
    rendered = json_schema(ToolSpec("t", "T", schema, _h))
    assert rendered.get("required", []) == required
    assert set(rendered["properties"]) == set(schema.__annotations__)


def test_in_tree_tools_render():
    """Every in-tree always-on tool renders to an object schema."""
    from lightfall.agents.bus_tools import _make_tools as bus
    from lightfall.agents.skill_tools import _make_tools as skills

    for t in [*bus(lambda: "x"), *skills(lambda: "x", lambda: None)]:
        s = json_schema(t)
        assert s["type"] == "object" and "properties" in s
