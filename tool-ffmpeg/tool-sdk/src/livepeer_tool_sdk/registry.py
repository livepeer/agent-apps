"""Registry — the @tool decorator and ToolDef container.

Tools are functions; the decorator wraps each one with a metadata
record that ``ToolApp`` reads at startup to expose the matching
``/run/<name>`` route. Schema validation is best-effort (no JSON-schema
compile step at registration time) — the runtime validator checks
shape, required keys, and declared numeric bounds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from sys import float_info
from typing import Any, Callable

from .errors import ToolError

ToolHandler = Callable[[dict[str, Any], Path, dict[str, Any]], dict[str, Any]]
ParamValidator = Callable[[dict[str, Any]], None]


@dataclass
class ToolDef:
    """A registered tool capability.

    ``handler`` receives ``(params, work_dir, auth)`` and returns a
    JSON-serializable dict containing at minimum ``output`` (relative
    path under ``work_dir``). The adapter uploads the file at that path
    and returns its URL to the orchestrator.
    """

    name: str
    handler: ToolHandler
    schema: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    media_inputs: tuple[tuple[str, ...], ...] = ()
    exactly_one: tuple[str, ...] = ()
    all_of: tuple[dict[str, Any], ...] = ()
    validate_params: ParamValidator | None = None

    def validate(self, params: dict[str, Any]) -> None:
        """Best-effort param validation. Raises ``ToolError`` on
        mismatch with status=400 so the adapter returns a clean error.
        """
        self._validate_fields(params, self.schema)
        if self.validate_params is not None:
            self.validate_params(params)

    def _validate_fields(
        self, params: dict[str, Any], schema: dict[str, Any], prefix: str = "",
    ) -> None:
        for key, spec in schema.items():
            label = f"{prefix}{key}"
            # Required if explicitly required=True; or implicitly when
            # the schema sets a `min` without a default — but `optional:
            # True` always trumps the implicit branch.
            if "required" in spec:
                required = bool(spec["required"])
            elif spec.get("optional"):
                required = False
            else:
                required = "default" not in spec and "min" in spec
            if key not in params:
                if required:
                    raise ToolError(
                        f"missing required param '{label}' for tool '{self.name}'",
                        status=400,
                    )
                continue
            self._check_one(label, params[key], spec)

    def _check_one(self, key: str, value: Any, spec: dict[str, Any]) -> None:
        kind = spec.get("type")
        if kind == "string" and not isinstance(value, str):
            raise ToolError(f"param '{key}' must be a string", status=400)
        if kind in ("integer", "number"):
            if kind == "integer":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ToolError(f"param '{key}' must be an integer", status=400)
            elif (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                # Compare directly so converting a giant int cannot overflow.
                or not -float_info.max <= value <= float_info.max
            ):
                raise ToolError(f"param '{key}' must be a finite number", status=400)
            mn, mx = spec.get("min"), spec.get("max")
            if mn is not None and value < mn:
                raise ToolError(f"param '{key}' must be at least {mn}", status=400)
            if mx is not None and value > mx:
                raise ToolError(f"param '{key}' must be at most {mx}", status=400)
        if kind == "array":
            if not isinstance(value, list):
                raise ToolError(f"param '{key}' must be an array", status=400)
            mn = spec.get("min")
            mx = spec.get("max")
            if mn is not None and len(value) < mn:
                raise ToolError(
                    f"param '{key}' has {len(value)} items; min is {mn}",
                    status=400,
                )
            if mx is not None and len(value) > mx:
                raise ToolError(
                    f"param '{key}' has {len(value)} items; max is {mx}",
                    status=400,
                )
            items = spec.get("items")
            if isinstance(items, dict) and items and all(
                isinstance(field, dict) and isinstance(field.get("type"), str)
                for field in items.values()
            ):
                for index, item in enumerate(value):
                    item_key = f"{key}[{index}]"
                    if not isinstance(item, dict):
                        raise ToolError(f"param '{item_key}' must be an object", status=400)
                    self._validate_fields(item, items, prefix=f"{item_key}.")
        enum = spec.get("enum")
        if enum is not None and value not in enum:
            raise ToolError(
                f"param '{key}' must be one of {enum}; got {value!r}",
                status=400,
            )


# Module-level registry populated by @tool decorator usage.
_REGISTRY: dict[str, ToolDef] = {}


def tool(
    name: str,
    *,
    schema: dict[str, Any] | None = None,
    description: str = "",
    media_inputs: tuple[tuple[str, ...], ...] = (),
    exactly_one: tuple[str, ...] = (),
    all_of: tuple[dict[str, Any], ...] = (),
    validate_params: ParamValidator | None = None,
) -> Callable[[ToolHandler], ToolHandler]:
    """Decorator that registers a function as a tool capability.

    The decorated function is returned unchanged so callers (and tests)
    can still invoke it directly — registration is a side effect that
    ``ToolApp`` consumes.

    Request documentation can declare required media inputs as groups of URL
    aliases, parameters from which callers must choose exactly one, and
    additional JSON Schema constraints.
    The optional ``validate_params`` callback receives the parameters after
    field validation. Raise ``ToolError`` with status 400 for invalid parameters.
    """

    def wrap(fn: ToolHandler) -> ToolHandler:
        td = ToolDef(
            name=name, handler=fn, schema=schema or {}, description=description,
            media_inputs=media_inputs, exactly_one=exactly_one,
            all_of=all_of,
            validate_params=validate_params,
        )
        if name in _REGISTRY:
            raise ValueError(
                f"tool '{name}' already registered — duplicate @tool decorator?"
            )
        _REGISTRY[name] = td
        return fn

    return wrap


def get_registered_tools() -> list[ToolDef]:
    """All tools registered in the current process."""
    return list(_REGISTRY.values())


def reset_registry_for_tests() -> None:
    """Clear the module-level registry. ONLY use in unit tests."""
    _REGISTRY.clear()
