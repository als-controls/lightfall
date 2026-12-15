"""MCP tools for user plan management.

Provides tools for Claude to create and manage user-defined Bluesky plans.
Plans are saved to ~/lightfall/plans/ and automatically loaded by the UserPlanService.
"""

from __future__ import annotations

import inspect
import re
from typing import Any, Union

from lightfall.plugins.tool_plugin import ToolPlugin
from lightfall.utils.git_tracker import GitTracker
from lightfall.utils.logging import logger

# User plan names become file names under the plans directory; anything but a
# plain identifier (e.g. "../../etc/passwd") must be refused by every tool.
_PLAN_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_BAD_PLAN_NAME = (
    "Invalid plan name. Must be a valid Python identifier "
    "(letters, numbers, underscore; must start with letter or underscore)."
)


def _valid_plan_name(name: object) -> bool:
    return isinstance(name, str) and bool(_PLAN_NAME_RE.match(name))


class PlanBuildError(ValueError):
    """A plan could not be built from the tool arguments (message is user-facing)."""


def _error_result(message: str) -> dict[str, Any]:
    import json

    return {
        "content": [{"type": "text", "text": json.dumps({"success": False, "error": message})}],
        "is_error": True,
    }


def _reason_md(args: dict) -> dict[str, str]:
    """RunEngine metadata for the agent's stated reason, if it gave one.

    Passed as a submit kwarg, which the engine forwards to ``RE(plan, **md)``,
    so it lands in every start document the plan opens (Tiled keeps it, and
    the logbook's run fragment shows it)."""
    reason = str(args.get("reason") or "").strip()
    return {"reason": reason} if reason else {}


class PlanToolsAgent(ToolPlugin):
    """MCP tools for creating and managing user plans.

    This plugin provides tools for Claude to:
    - Create new user plans from Python code
    - (Future) List, get, and delete user plans
    """

    @property
    def name(self) -> str:
        """Plugin name."""
        return "plan_tools"

    @property
    def description(self) -> str:
        """Human-readable description of what this plugin provides."""
        return "Tools for creating and managing user plans"

    @property
    def category(self) -> str:
        """Category for grouping in settings UI."""
        return "acquisition"

    def _get_catalog(self):
        """Get the device catalog instance."""
        from lightfall.devices import DeviceCatalog

        return DeviceCatalog.get_instance()

    @staticmethod
    def _is_str_annotation(annotation: Any) -> bool:
        """Check if a parameter annotation indicates a plain string type.

        Handles both real type objects (``str``) and stringified
        annotations produced by ``from __future__ import annotations``
        (``"str"``).  Returns True for ``str``, ``Optional[str]``,
        ``str | None``, etc.  Returns False for device-related
        annotations (Annotated types with DeviceFilter, Motor,
        Detector, Any, etc.) so those get resolved.
        """
        if annotation is str:
            return True
        # Stringified annotations (from __future__ import annotations)
        if isinstance(annotation, str):
            stripped = annotation.strip()
            if stripped == "str":
                return True
            # Optional[str], str | None, Union[str, None]
            if stripped in ("Optional[str]", "str | None", "Union[str, None]"):
                return True
            return False
        # Real type objects — handle Optional[str], str | None, Union[str, None]
        origin = getattr(annotation, "__origin__", None)
        if origin is Union:
            args = getattr(annotation, "__args__", ())
            non_none = [a for a in args if a is not type(None)]
            return len(non_none) == 1 and non_none[0] is str
        return False

    @staticmethod
    def _numeric_target_type(annotation: Any) -> type | None:
        """Return ``float`` or ``int`` if the annotation declares one of those
        as the underlying scalar type, else ``None``.

        Unwraps ``Annotated[T, ...]``, ``Optional[T]`` / ``T | None``, and
        ``Union[T, None]``. Stringified annotations (``"float"``,
        ``"Optional[float]"``, ``"Annotated[int, ...]"``) are matched by
        substring on the head token, since we don't have access to the
        original namespace to actually evaluate them.

        Used to coerce JSON ints to Python floats for plan parameters
        annotated as ``float`` — without coercion, ``mv(motor, -5)``
        leaves the motor's setpoint sim_state as a Python int, which
        propagates through ``describe()`` as ``dtype="integer"`` for
        ophyd-fakes devices and bakes the Tiled SQL column as int64.
        First fractional position written to that column then raises
        ``ArrowInvalid``.
        """
        # Stringified path: "float", "Annotated[float, ...]", "float | None", etc.
        if isinstance(annotation, str):
            head = annotation.strip()
            # Strip Annotated[T, ...] -> T
            if head.startswith("Annotated[") and "," in head:
                head = head[len("Annotated["):].split(",", 1)[0].strip()
            # Strip Optional[T] / Union[T, None] / T | None
            if head.startswith("Optional["):
                head = head[len("Optional["):-1].strip()
            elif head.startswith("Union[") and "None" in head:
                args = [a.strip() for a in head[len("Union["):-1].split(",")]
                non_none = [a for a in args if a not in ("None", "type(None)")]
                head = non_none[0] if len(non_none) == 1 else head
            elif "| None" in head:
                head = head.split("|", 1)[0].strip()
            if head == "float":
                return float
            if head == "int":
                return int
            return None

        # Real type objects.
        # Annotated[T, ...] - the underlying type is in __origin__'s arg list,
        # but typing.get_args() works for both real Annotated and Union too.
        try:
            from typing import Annotated, get_args, get_origin
            origin = get_origin(annotation)
            if origin is Annotated:
                # First arg is the underlying type; rest are metadata.
                args = get_args(annotation)
                if args:
                    return PlanToolsAgent._numeric_target_type(args[0])
        except Exception:
            origin = getattr(annotation, "__origin__", None)

        # Optional[T] / Union[T, None]
        if origin is Union:
            args = getattr(annotation, "__args__", ())
            non_none = [a for a in args if a is not type(None)]
            if len(non_none) == 1:
                return PlanToolsAgent._numeric_target_type(non_none[0])

        if annotation is float:
            return float
        if annotation is int:
            return int
        return None

    def _resolve_plan_params(
        self, plan_info: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Resolve string device names to actual ophyd device objects.

        Inspects plan parameters and resolves string device names
        via the DeviceCatalog.  Parameters whose type annotation is
        ``str`` are left untouched — they are data-field names, not
        device references (e.g. ``target_field`` in adaptive / tune
        plans).

        Args:
            plan_info: PlanInfo with parameter metadata.
            params: Raw parameters dict (device names as strings).

        Returns:
            Dict with device strings replaced by ophyd device objects.
        """
        resolved = dict(params)

        try:
            catalog = self._get_catalog()
        except Exception:
            return resolved

        for p_info in plan_info.parameters:
            if p_info.name not in resolved:
                continue

            # Skip parameters annotated as plain str — they are field
            # names, not device names (e.g. target_field for tune/adaptive).
            if self._is_str_annotation(p_info.annotation):
                continue

            val = resolved[p_info.name]

            # Coerce JSON ints to Python floats for parameters annotated as
            # float. The MCP wire format encodes JSON numbers without a
            # type tag, so ``{"start": -5}`` decodes as ``int``. Passing an
            # int through ``mv(motor, -5)`` leaves the ophyd-fakes
            # setpoint sim_state as a Python int, ``describe()`` reports
            # ``dtype="integer"``, the Tiled SQL column is baked as
            # int64, and the first fractional scan position raises
            # ``ArrowInvalid: Float value … was truncated converting to
            # int64`` mid-run.
            if (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and self._numeric_target_type(p_info.annotation) is float
                and not isinstance(val, float)
            ):
                resolved[p_info.name] = float(val)
                continue

            # List of strings → resolve each as a device
            if isinstance(val, list) and all(isinstance(v, str) for v in val):
                devices = []
                for dev_name in val:
                    dev = catalog.get_ophyd_device(dev_name)
                    if dev is None:
                        raise ValueError(f"Device '{dev_name}' not found in catalog")
                    devices.append(dev)
                resolved[p_info.name] = devices
            elif isinstance(val, str):
                # Try to resolve as a device; if not found, leave as string
                dev = catalog.get_ophyd_device(val)
                if dev is not None:
                    resolved[p_info.name] = dev

        return resolved

    def _validate_plan_code(self, code: str, name: str) -> tuple[bool, str | None]:
        """Validate plan code without writing to disk.

        Performs in-memory validation:
        1. Syntax check via compile()
        2. Execution in isolated namespace to check imports
        3. Verify 'plan' callable exists
        4. Verify 'plan' is a generator function

        Args:
            code: Python source code for the plan.
            name: Plan name (for error messages).

        Returns:
            Tuple of (is_valid, error_message). error_message is None if valid.
        """
        # 1. Syntax check
        try:
            compile(code, f"{name}.py", "exec")
        except SyntaxError as e:
            return False, f"Syntax error at line {e.lineno}: {e.msg}"

        # 2. Execute in isolated namespace to check for import errors
        namespace: dict[str, Any] = {}
        try:
            exec(code, namespace)
        except Exception as e:
            return False, f"Execution error: {type(e).__name__}: {e}"

        # 3. Check for 'plan' callable
        if "plan" not in namespace:
            return False, "Missing required 'plan' function"

        if not callable(namespace["plan"]):
            return False, "'plan' must be a callable (function)"

        # 4. Check it's a generator function
        if not inspect.isgeneratorfunction(namespace["plan"]):
            return False, "'plan' must be a generator function (use 'yield from')"

        return True, None

    def _compile_plan_code(self, code: str):
        """Compile a generator-body code string into a zero-argument plan function.

        The namespace holds numpy, bp/bps/bpp and every ophyd device in the
        catalog by name. Raises PlanBuildError with a user-facing message.
        """
        import textwrap

        namespace: dict[str, Any] = {}
        try:
            import numpy as np
            namespace["np"] = np
            namespace["numpy"] = np
        except ImportError:
            pass

        try:
            import bluesky.plan_stubs as bps
            import bluesky.plans as bp
            import bluesky.preprocessors as bpp
            namespace["bp"] = bp
            namespace["bps"] = bps
            # bpp.run_decorator is the standard way to wrap per-step
            # plans in a proper Bluesky run; pre-importing it removes
            # one common shape of "I forgot to open_run" errors.
            namespace["bpp"] = bpp
        except ImportError as e:
            raise PlanBuildError("bluesky is not installed") from e

        try:
            catalog = self._get_catalog()
            for dev_name, dev_obj in catalog.get_all_ophyd_devices().items():
                namespace[dev_name] = dev_obj
        except Exception as e:
            logger.debug("Could not inject devices into namespace: {}", e)

        wrapper = f"def _plan():\n{textwrap.indent(code, '    ')}\n"
        try:
            exec(compile(wrapper, "<plan_code>", "exec"), namespace)
        except SyntaxError as e:
            raise PlanBuildError(f"Syntax error at line {e.lineno}: {e.msg}") from e
        except Exception as e:
            raise PlanBuildError(f"Code execution error: {type(e).__name__}: {e}") from e

        plan_func = namespace.get("_plan")
        if plan_func is None:
            raise PlanBuildError("Internal error: plan function not created")
        return plan_func

    def _registered_plan(self, plan_name: str, params: dict):
        """Build a generator for a registered plan. Raises PlanBuildError."""
        from lightfall.acquire.plans.registry import get_registry

        registry = get_registry()
        plan_info = registry.get_plan(plan_name)
        if plan_info is None:
            raise PlanBuildError(
                f"Plan '{plan_name}' not found; available: {', '.join(registry.plan_names)}"
            )
        try:
            resolved = self._resolve_plan_params(plan_info, params)
        except Exception as e:
            raise PlanBuildError(f"Parameter resolution error: {e}") from e
        return plan_info.func(**resolved)

    def create_tools(self) -> list[Any]:
        """Create plan management MCP tools.

        Returns:
            List of tool functions.
        """
        from lightfall.agents.tooling import tool

        @tool(
            name="lightfall_create_user_plan",
            description="""Create a Lightfall user plan from Python code.

A valid Lightfall plan file must:
- Be valid Python syntax
- Export a callable named `plan` (generator function)
- Include a module docstring describing the plan
- Use proper type hints for UI widget generation (see below)

## Type Hints for UI Generation

Lightfall auto-generates parameter UI from type hints. Use `typing.Annotated` with
annotations from `lightfall.ui.annotations` for proper device selection widgets.

### Required imports:
```python
from __future__ import annotations
from typing import Annotated, Any, Generator
import bluesky.plans as bp
from lightfall.ui.annotations import DeviceFilter, DeviceDefault, Unit, Decimals, Range
```

### Device Parameters (IMPORTANT for device selection UI):

Single device (motor/positioner) - use parameter name OR DeviceFilter:
```python
motor: Annotated[Any, DeviceFilter(category="motor")]
# Or with pre-selection:
motor: Annotated[Any, DeviceFilter(category="motor"), DeviceDefault("sample_x")]
```

Multiple devices (detectors) - use list type:
```python
detectors: Annotated[list[Any], DeviceFilter(category="detector")]
# Or filter by device class:
detectors: Annotated[list[Any], DeviceFilter(device_class="AreaDetector")]
```

DeviceFilter options:
- category: "motor", "detector", "sensor", "positioner", etc.
- device_class: specific class like "EpicsMotor", "AreaDetector"
- group: tag group like "areadetectors"
- name_pattern: regex pattern for device names

### Numeric Parameters (for formatted input):
```python
energy: Annotated[float, Unit("eV")]
position: Annotated[float, Unit("mm"), Decimals(3)]
num_points: Annotated[int, Range(min=1, max=1000)]
exposure: Annotated[float, Unit("s"), Range(min=0.001, max=60.0)] = 1.0
```

### Complete Example:
```python
\"\"\"grid_scan - 2D grid scan with detector.\"\"\"
from __future__ import annotations
from typing import Annotated, Any, Generator
import bluesky.plans as bp
from lightfall.ui.annotations import DeviceFilter, DeviceDefault, Unit, Range

def plan(
    detectors: Annotated[list[Any], DeviceFilter(category="detector")],
    motor_x: Annotated[Any, DeviceFilter(category="motor")],
    motor_y: Annotated[Any, DeviceFilter(category="motor")],
    x_start: Annotated[float, Unit("mm")] = -5.0,
    x_stop: Annotated[float, Unit("mm")] = 5.0,
    y_start: Annotated[float, Unit("mm")] = -5.0,
    y_stop: Annotated[float, Unit("mm")] = 5.0,
    num_x: Annotated[int, Range(min=1, max=100)] = 10,
    num_y: Annotated[int, Range(min=1, max=100)] = 10,
) -> Generator[Any, Any, Any]:
    \"\"\"Perform a 2D grid scan.

    Args:
        detectors: Detectors to read at each point.
        motor_x: Motor for X axis.
        motor_y: Motor for Y axis.
        x_start: X axis start position.
        x_stop: X axis end position.
        y_start: Y axis start position.
        y_stop: Y axis end position.
        num_x: Number of X points.
        num_y: Number of Y points.
    \"\"\"
    yield from bp.grid_scan(detectors, motor_y, y_start, y_stop, num_y,
                            motor_x, x_start, x_stop, num_x)
```

Plans are saved to ~/lightfall/plans/ and immediately available in the Plan Runner.""",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Plan name (becomes filename, e.g., 'my_scan' -> my_scan.py). Must be a valid Python identifier.",
                    },
                    "code": {
                        "type": "string",
                        "description": "Complete Python source code for the plan file",
                    },
                    "description": {
                        "type": "string",
                        "description": "Brief description of what the plan does (for logging/confirmation)",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "If true, overwrite existing plan with same name. Default: false",
                        "default": False,
                    },
                },
                "required": ["name", "code", "description"],
            },
        )
        async def create_user_plan(args: dict) -> dict[str, Any]:
            """Create a user plan from Python code (MCP envelope around _create_user_plan)."""
            from lightfall.plugins.agents._mcp_helpers import mcp_result

            result = await _create_user_plan(args)
            return mcp_result(result, is_error=not result.get("success", False))

        async def _create_user_plan(args: dict) -> dict[str, Any]:
            """Create a user plan from Python code."""
            from lightfall.acquire.plans.user_plans import UserPlanService

            name = args["name"]
            code = args["code"]
            description = args["description"]
            overwrite = args.get("overwrite", False)

            # Validate name is a valid Python identifier
            if not _valid_plan_name(name):
                return {"success": False, "error": _BAD_PLAN_NAME}

            # Validate code in-memory before writing
            is_valid, error = self._validate_plan_code(code, name)
            if not is_valid:
                return {
                    "success": False,
                    "error": error,
                }

            # Get plans directory from UserPlanService
            try:
                service = UserPlanService.get_instance()
                plans_dir = service.get_plans_directory()
            except Exception as e:
                logger.error("Failed to get UserPlanService: {}", e)
                return {
                    "success": False,
                    "error": f"Failed to access user plans service: {e}",
                }

            file_path = plans_dir / f"{name}.py"

            # Check for existing file
            if file_path.exists() and not overwrite:
                return {
                    "success": False,
                    "error": f"Plan '{name}' already exists. Set overwrite=true to replace it.",
                }

            # Write the file
            try:
                file_path.write_text(code, encoding="utf-8")
            except Exception as e:
                logger.error("Failed to write plan file {}: {}", file_path, e)
                return {
                    "success": False,
                    "error": f"Failed to write plan file: {e}",
                }

            # The UserPlanService's file watcher will auto-detect and load the plan.
            # We can also explicitly trigger a load to ensure it's available immediately.
            try:
                # description is required by input_schema, but the guard handles
                # direct calls (e.g., from unit tests) that may pass ""
                commit_msg = f"agent: {description}" if description else None
                service.load_plan_from_file(file_path, commit_msg=commit_msg)
            except Exception as e:
                logger.warning("Plan file written but failed to load: {}", e)
                # File was written successfully, so we return success
                # The file watcher should pick it up eventually

            logger.info(
                "Created user plan '{}': {} (overwrite={})",
                name,
                description,
                overwrite,
            )

            return {
                "success": True,
                "message": f"Plan '{name}' created successfully",
                "path": str(file_path),
                "description": description,
            }

        @tool(
            name="lightfall_list_plans",
            description="""List all registered plans available in the Lightfall plan registry.

Returns plan names, categories, descriptions, and parameter signatures.
Use this to discover what plans are available before running one with lightfall_run_plan.

Optionally filter by category (e.g., "scan", "count", "alignment", "user").""",
            input_schema={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Optional category filter (e.g., 'scan', 'count', 'alignment', 'user', 'general')",
                    },
                },
            },
        )
        async def list_plans(args: dict) -> dict[str, Any]:
            """List all registered plans."""
            import json

            from lightfall.acquire.plans.registry import get_registry

            registry = get_registry()
            category = args.get("category")
            plans = registry.list_plans(category=category)

            result = []
            for plan_info in plans:
                params = []
                for p in plan_info.parameters:
                    param = {
                        "name": p.name,
                        "type": p.type_name,
                        "required": p.required,
                    }
                    if p.description:
                        param["description"] = p.description
                    if not p.required and p.default is not inspect.Parameter.empty:
                        param["default"] = repr(p.default)
                    params.append(param)

                result.append({
                    "name": plan_info.name,
                    "display_name": plan_info.get_display_name(),
                    "category": plan_info.category,
                    "description": plan_info.description,
                    "parameters": params,
                })

            return {
                "content": [{
                    "type": "text",
                    "text": json.dumps({"plans": result, "total": len(result)}, indent=2),
                }]
            }

        @tool(
            name="lightfall_run_plan",
            description="""Run a registered plan from the Lightfall plan registry by name.

Use lightfall_list_plans first to see available plans and their parameters.
The plan is submitted to the RunEngine queue and executed asynchronously.

Parameters are passed as a JSON object. Device parameters should use device
names as strings — they will be resolved from the device registry automatically.

Example:
  lightfall_run_plan(plan_name="scan", params={"detectors": ["det1"], "motor": "motor1", "start": -5, "stop": 5, "num": 21})
  lightfall_run_plan(plan_name="count", params={"detectors": ["det1"], "num": 5, "delay": 1.0})""",
            input_schema={
                "type": "object",
                "properties": {
                    "plan_name": {
                        "type": "string",
                        "description": "Name of the registered plan to run (e.g., 'scan', 'count', 'rel_scan')",
                    },
                    "params": {
                        "type": "object",
                        "description": "Parameters to pass to the plan function. Device names (strings) are resolved automatically.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why you are running this plan now, in one sentence for the scientist reading the logbook (e.g. 'Re-centre the sample after the beam refill moved the peak'). Recorded in the run's start document and the logbook.",
                    },
                },
                "required": ["plan_name", "reason"],
            },
        )
        async def run_plan(args: dict) -> dict[str, Any]:
            """Run a registered plan by name."""
            import json

            from lightfall.acquire.engine import get_engine
            from lightfall.acquire.plans.registry import get_registry
            from lightfall.auth.engine_guard import agent_denial

            if denied := agent_denial():
                return _error_result(denied)
            plan_name = args["plan_name"]
            params = args.get("params", {})

            # Look up the plan
            registry = get_registry()
            plan_info = registry.get_plan(plan_name)
            if plan_info is None:
                available = registry.plan_names
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": False,
                            "error": f"Plan '{plan_name}' not found",
                            "available_plans": available,
                        }),
                    }],
                    "is_error": True,
                }

            # Resolve device names to device objects
            resolved_params = {}
            try:
                resolved_params = self._resolve_plan_params(plan_info, params)
            except Exception as e:
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": False,
                            "error": f"Parameter resolution error: {e}",
                        }),
                    }],
                    "is_error": True,
                }

            # Create the plan generator and submit
            try:
                engine = get_engine()
                plan_generator = plan_info.func(**resolved_params)
                proc_id = engine.submit(
                    plan_generator, name=plan_name, skip_pre_submit=True,
                    checkpoint_source="agent", **_reason_md(args),
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": True,
                            "message": f"Plan '{plan_name}' submitted to RunEngine",
                            "procedure_id": proc_id,
                            "engine_state": engine.state_name,
                        }),
                    }]
                }
            except Exception as e:
                logger.error("Failed to submit plan '{}': {}", plan_name, e)
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": False,
                            "error": f"Failed to submit plan: {e}",
                        }),
                    }],
                    "is_error": True,
                }

        @tool(
            name="lightfall_run_plan_code",
            description="""Run arbitrary Python code as a Bluesky plan in the Lightfall RunEngine.

The code string is executed in an isolated namespace with common imports available.
The code MUST define a generator (using yield from) that produces Bluesky messages.

The code is wrapped in a function and executed — you write the body of a generator function.

Pre-imported in the execution namespace:
- bluesky.plans as bp
- bluesky.plan_stubs as bps
- bluesky.preprocessors as bpp   (for @bpp.run_decorator)
- All devices from the device registry (by name)
- numpy as np

Example code strings:
  "yield from bp.scan([det], motor1, -5, 5, 21)"
  "yield from bp.count([det], num=5, delay=1.0)"
  "for i in range(3):\\n    yield from bp.scan([det], motor1, -i, i, 11)"

Bluesky run metadata (md={...}) — RESERVED KEYS:
  Bluesky's document schema enforces strict types for several md keys. If
  you set one of these with the wrong type, `bps.open_run` raises a
  validation error and the plan never starts (ncs_wait_for_idle will then
  return status='plan_never_started' with last_run=null). Reserved keys
  and their required types:
    scan_id     : int         (auto-incremented; do not set manually)
    plan_name   : str         (free-form, but must be a string)
    time        : float       (seconds since epoch; usually auto)
    uid         : str         (auto-generated UUID; do not set manually)
    detectors   : list[str]
    motors      : list[str]
  Use NON-reserved keys for human labels:
    cycle_tag   : "fine_lift_cycle1"
    note        : "drift study, run 2"
    label, tag, comment, sample_id, ...
  Concretely: `md={"scan_id": "lift_cycle1"}` will FAIL — scan_id must be
  int. Use `md={"cycle_tag": "lift_cycle1", "plan_name": "rel_lift_held"}`
  instead.

Ad-hoc reads — DO NOT call `bps.trigger_and_read` outside a run:
  A bare `yield from bps.trigger_and_read([det])` (no `@bpp.run_decorator`
  and no `bps.open_run`) raises IllegalMessageSequence. Either wrap your
  reads in `@bpp.run_decorator(md={...})` or use the `quick_read` tool
  exposed by the reflection_alignment skill, which wraps a single read in
  a proper run.

After submitting, call `ncs_wait_for_idle(include_last_run=true)` and
inspect its `status` — 'plan_never_started' means open_run failed and
there is NO new run document to fit data from.

WARNING: This executes arbitrary code in the RunEngine context. Use with caution.""",
            input_schema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Python code string that yields Bluesky plan messages. Written as the body of a generator function.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Brief description of what this plan does (for logging and queue display)",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why you are running this plan now, in one sentence for the scientist reading the logbook (e.g. 'Re-centre the sample after the beam refill moved the peak'). Recorded in the run's start document and the logbook.",
                    },
                },
                "required": ["code", "reason"],
            },
        )
        async def run_plan_code(args: dict) -> dict[str, Any]:
            """Run arbitrary code as a Bluesky plan."""
            import json

            from lightfall.acquire.engine import get_engine
            from lightfall.auth.engine_guard import agent_denial

            if denied := agent_denial():
                return _error_result(denied)
            code = args["code"]
            description = args.get("description", "ad-hoc plan")

            try:
                plan_func = self._compile_plan_code(code)
            except PlanBuildError as e:
                return _error_result(str(e))

            # Submit to engine
            try:
                engine = get_engine()
                plan_generator = plan_func()
                proc_id = engine.submit(
                    plan_generator, name=description, skip_pre_submit=True,
                    checkpoint_source="agent", **_reason_md(args),
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": True,
                            "message": f"Plan '{description}' submitted to RunEngine",
                            "procedure_id": proc_id,
                            "engine_state": engine.state_name,
                        }),
                    }]
                }
            except Exception as e:
                logger.error("Failed to submit plan code: {}", e)
                return {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "success": False,
                            "error": f"Failed to submit plan: {e}",
                        }),
                    }],
                    "is_error": True,
                }

        @tool(
            name="lightfall_preview_plan",
            description="""Dry-run a plan and report what it WOULD do, without moving anything.

Takes either plan_name (+ params), like lightfall_run_plan, or code, like
lightfall_run_plan_code. The plan is driven through bluesky's
RunEngineSimulator: set/trigger messages are recorded, never executed;
read/locate are answered from the real devices (read-only), so relative
plans preview against real positions.

Returns: runs opened/closed, number of events, detectors triggered, and per
moved device its target range, start position, limits, travel and any
targets its own limits reject; a rough duration lower bound (sleeps +
exposure + travel/velocity); and warnings (limit violations, large moves,
shutter/valve/HV-like devices, motors left away from their start, runs with
no detector or no events, open/close mismatch, plans that raise).

Run this before every plan you wrote yourself, and summarise the result to
the user before running it. NOTE: the plan's Python still executes, so a
plan that calls device methods directly (motor.set(...)) instead of yielding
messages would act on hardware here too. Never write such plans.""",
            input_schema={
                "type": "object",
                "properties": {
                    "plan_name": {
                        "type": "string",
                        "description": "Registered plan name (use with params). Omit when giving code.",
                    },
                    "params": {
                        "type": "object",
                        "description": "Parameters for plan_name; device names are resolved automatically.",
                    },
                    "code": {
                        "type": "string",
                        "description": "Generator-body code, as for lightfall_run_plan_code. Omit when giving plan_name.",
                    },
                },
            },
        )
        async def preview_plan_tool(args: dict) -> dict[str, Any]:
            """Simulate a plan and summarise it."""
            import asyncio
            import json

            from lightfall.acquire.plans.preview import preview_plan

            plan_name = args.get("plan_name")
            code = args.get("code")
            if bool(plan_name) == bool(code):
                return _error_result("Give exactly one of plan_name or code.")

            def _build_and_preview():
                if code:
                    plan = self._compile_plan_code(code)()
                else:
                    plan = self._registered_plan(plan_name, args.get("params") or {})
                return preview_plan(plan).to_dict()

            try:
                # Device reads may block on CA; keep them off the agent's loop.
                summary = await asyncio.to_thread(_build_and_preview)
            except PlanBuildError as e:
                return _error_result(str(e))
            return {"content": [{"type": "text", "text": json.dumps(summary, indent=2, default=str)}]}

        @tool(
            name="lightfall_get_user_plan",
            description="Read the source code of a user plan by name.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Plan name (without .py extension)",
                    },
                },
                "required": ["name"],
            },
        )
        async def get_user_plan(args: dict) -> dict[str, Any]:
            """Read source code of a user plan."""
            from lightfall.acquire.plans.user_plans import UserPlanService
            from lightfall.plugins.agents._mcp_helpers import mcp_result

            name = args["name"]
            if not _valid_plan_name(name):
                return mcp_result({"success": False, "error": _BAD_PLAN_NAME}, is_error=True)

            try:
                service = UserPlanService.get_instance()
                plans_dir = service.get_plans_directory()
            except Exception as e:
                return mcp_result({"success": False, "error": f"Failed to access user plans service: {e}"}, is_error=True)

            file_path = plans_dir / f"{name}.py"
            if not file_path.exists():
                return mcp_result({"success": False, "error": f"Plan '{name}' not found at {file_path}"}, is_error=True)

            try:
                code = file_path.read_text(encoding="utf-8")
                return mcp_result({
                    "success": True,
                    "name": name,
                    "path": str(file_path),
                    "code": code,
                })
            except Exception as e:
                return mcp_result({"success": False, "error": f"Failed to read plan: {e}"}, is_error=True)

        @tool(
            name="lightfall_delete_user_plan",
            description="Delete a user plan by name. Requires confirm=true.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Plan name (without .py extension)",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Must be true to confirm deletion",
                    },
                },
                "required": ["name", "confirm"],
            },
        )
        async def delete_user_plan(args: dict) -> dict[str, Any]:
            """Delete a user plan."""
            from lightfall.acquire.plans.user_plans import UserPlanService
            from lightfall.plugins.agents._mcp_helpers import mcp_result

            name = args["name"]
            if not _valid_plan_name(name):
                return mcp_result({"success": False, "error": _BAD_PLAN_NAME}, is_error=True)
            confirm = args.get("confirm", False)

            if not confirm:
                return mcp_result({"success": False, "error": "Deletion not confirmed. Set confirm=true to delete."}, is_error=True)

            try:
                service = UserPlanService.get_instance()
                plans_dir = service.get_plans_directory()
            except Exception as e:
                return mcp_result({"success": False, "error": f"Failed to access user plans service: {e}"}, is_error=True)

            file_path = plans_dir / f"{name}.py"
            if not file_path.exists():
                return mcp_result({"success": False, "error": f"Plan '{name}' not found at {file_path}"}, is_error=True)

            try:
                # Unload from the registry BEFORE removing the file so that
                # lightfall_list_plans / lightfall_run_plan don't briefly see a stale
                # entry in the window between unlink() and the watcher's
                # _on_file_changed callback. The watcher will fire later as
                # a no-op (plan already unloaded; commit_removal is a no-op
                # via `git diff --cached --quiet`).
                service._unload_plan(name)
                file_path.unlink()
                GitTracker.get_instance().commit_removal(
                    [file_path], f"agent: delete plan {name}"
                )
                logger.info("Deleted user plan '{}'", name)
                return mcp_result({
                    "success": True,
                    "message": f"Plan '{name}' deleted",
                    "path": str(file_path),
                })
            except Exception as e:
                return mcp_result({"success": False, "error": f"Failed to delete plan: {e}"}, is_error=True)

        return [
            create_user_plan, list_plans, run_plan, run_plan_code, preview_plan_tool,
            get_user_plan, delete_user_plan,
        ]


def build_registered_plan(plan_name: str, params: dict | None = None):
    """A generator for a registered plan, device names resolved, exactly as
    ``lightfall_run_plan`` builds it. Raises :class:`PlanBuildError`."""
    return PlanToolsAgent()._registered_plan(plan_name, params or {})


async def preview_registered_plan(plan_name: str, params: dict | None = None) -> dict[str, Any]:
    """Simulate a registered plan (no hardware moves) and return ``PlanPreview.to_dict()``.

    Used to check a ``lightfall_run_plan`` call against approved work before it runs.
    Raises if the session may not run plans or the plan cannot be built.
    """
    import asyncio

    from lightfall.acquire.plans.preview import preview_plan
    from lightfall.auth.engine_guard import agent_denial

    if denied := agent_denial():
        raise PermissionError(denied)

    def _build_and_preview():
        return preview_plan(build_registered_plan(plan_name, params)).to_dict()

    # Device reads may block on CA; keep them off the agent's loop.
    return await asyncio.to_thread(_build_and_preview)
