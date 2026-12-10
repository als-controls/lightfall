"""The verifier's ``story`` tool server: read-only evidence about a finished run."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from lightfall.agents.tooling import ToolServer, as_tool_spec, tool

EVIDENCE_TOOLS = ("trace_query", "read_device", "list_runs", "run_summary", "final_snapshot",
                  "final_screenshot")


def _text(data: Any, is_error: bool = False) -> dict:
    text = data if isinstance(data, str) else json.dumps(data, default=str, indent=1)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["is_error"] = True
    return out


def runs_from_documents(documents: list[tuple[str, dict]]) -> list[dict]:
    """One summary per run from (name, doc) pairs: plan, args, events, exit status."""
    runs: dict[str, dict] = {}
    descriptors: dict[str, str] = {}
    for name, doc in documents:
        if name == "start":
            runs[doc.get("uid")] = {"uid": doc.get("uid"), "plan": doc.get("plan_name"),
                                    "plan_args": doc.get("plan_args"),
                                    "motors": doc.get("motors"),
                                    "detectors": doc.get("detectors"),
                                    "submitted_by": doc.get("submitted_by"),
                                    "events": 0, "exit_status": None}
        elif name == "descriptor":
            descriptors[doc.get("uid")] = doc.get("run_start")
        elif name == "event":
            run = runs.get(descriptors.get(doc.get("descriptor")))
            if run is not None:
                run["events"] += 1
        elif name == "stop":
            run = runs.get(doc.get("run_start"))
            if run is not None:
                run["exit_status"] = doc.get("exit_status")
                run["reason"] = doc.get("reason") or None
    return list(runs.values())


def evidence_server(trace, host) -> ToolServer:
    """Tools over *trace* (a Trace) and *host* (a ``StoryHost``: devices, runs, window)."""
    from lightfall.claude._internal.threading import run_on_main_thread

    def gui(fn, *args):
        return asyncio.to_thread(run_on_main_thread, fn, *args)

    @tool(name="trace_query",
          description="Events the run recorded, oldest first. Filter by kind (glob, e.g. "
                      "'run_*', 'device_change', 'assistant_tool', 'toast') and/or text. "
                      "A subagent the assistant started counts as the assistant: its "
                      "tool calls are assistant_tool events with 'via' set, and its "
                      "report back is assistant_subagent_result.",
          input_schema={"type": "object", "properties": {
              "kind": {"type": "string"}, "contains": {"type": "string"},
              "limit": {"type": "number", "description": "Default 100."}}})
    async def trace_query(args: dict) -> dict:
        return _text(trace.query(kind=args.get("kind") or None,
                                 contains=args.get("contains") or None,
                                 limit=int(args.get("limit") or 100)))

    @tool(name="read_device",
          description="The current value of a device (position for positioners, state for "
                      "shutters and switches).",
          input_schema={"type": "object", "properties": {"name": {"type": "string"}},
                        "required": ["name"]})
    async def read_device(args: dict) -> dict:
        name = str(args.get("name", ""))

        def read():
            devices = host.devices()
            dev = devices.get(name)
            if dev is None:
                return None, sorted(devices)[:60]
            if hasattr(dev, "position"):
                return float(dev.position), None
            return dev.state.get(), None

        value, names = await gui(read)
        if names is not None:
            return _text(f"no device '{name}'; devices: {names}", is_error=True)
        return _text({"name": name, "value": value})

    @tool(name="list_runs", description="Every Bluesky run recorded: uid, plan, events, "
                                        "exit status.",
          input_schema={"type": "object", "properties": {}})
    async def list_runs(args: dict) -> dict:
        return _text([{k: r[k] for k in ("uid", "plan", "events", "exit_status")}
                      for r in runs_from_documents(host.documents())])

    @tool(name="run_summary", description="Details of one run: plan arguments, motors, "
                                          "detectors, events, exit status.",
          input_schema={"type": "object", "properties": {"uid": {"type": "string"}},
                        "required": ["uid"]})
    async def run_summary(args: dict) -> dict:
        uid = str(args.get("uid", ""))
        for r in runs_from_documents(host.documents()):
            if r["uid"] and r["uid"].startswith(uid):
                return _text(r)
        return _text(f"no run with uid starting '{uid}'", is_error=True)

    @tool(name="final_snapshot", description="What the window shows now, as the UI outline "
                                             "(optionally scope=<panel or dialog name>).",
          input_schema={"type": "object", "properties": {"scope": {"type": "string"}}})
    async def final_snapshot(args: dict) -> dict:
        from lightfall.ui.surface.snapshot import snapshot

        try:
            return _text(await gui(snapshot, args.get("scope") or None, 400))
        except Exception as e:  # noqa: BLE001
            return _text(str(e).split("\n", 1)[0], is_error=True)

    @tool(name="final_screenshot", description="A screenshot of the window now.",
          input_schema={"type": "object", "properties": {}})
    async def final_screenshot(args: dict) -> dict:
        from lightfall.claude.tools.screenshot import capture_screenshot_b64

        data = await gui(capture_screenshot_b64, host.window)
        if not data:
            return _text("screenshot failed", is_error=True)
        return {"content": [{"type": "image", "data": data, "mimeType": "image/png"}]}

    tools = (trace_query, read_device, list_runs, run_summary, final_snapshot,
             final_screenshot)
    return ToolServer("story-evidence", "0.1.0", tuple(as_tool_spec(t) for t in tools))
