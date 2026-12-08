"""Unit tests for the @tool decorator + ToolDef.validate logic."""

from __future__ import annotations

import pytest

from livepeer_tool_sdk import tool
from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_sdk.registry import (
    ToolDef,
    get_registered_tools,
    reset_registry_for_tests,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


def test_tool_decorator_registers_with_metadata():
    @tool(
        "my-tool",
        schema={"x": {"type": "number"}},
        description="testing",
    )
    def handler(params, work_dir, auth):  # noqa: D401
        return {"output": "out.bin"}

    tools = get_registered_tools()
    assert len(tools) == 1
    td = tools[0]
    assert td.name == "my-tool"
    assert td.description == "testing"
    assert td.schema == {"x": {"type": "number"}}
    # Decorator returns the original function unchanged.
    assert handler.__name__ == "handler"


def test_duplicate_registration_raises():
    @tool("dup")
    def a(p, w, a):
        return {"output": "x"}

    with pytest.raises(ValueError, match="dup"):

        @tool("dup")
        def b(p, w, a):
            return {"output": "x"}


def test_validate_required_param_missing():
    td = ToolDef(
        name="x",
        handler=lambda p, w, a: {"output": "out"},
        schema={"foo": {"type": "string", "min": 1}},
    )
    with pytest.raises(ToolError) as exc:
        td.validate({})
    assert exc.value.status == 400
    assert "foo" in exc.value.message


def test_validate_string_type_check():
    td = ToolDef(
        name="x",
        handler=lambda p, w, a: {"output": "out"},
        schema={"name": {"type": "string"}},
    )
    with pytest.raises(ToolError):
        td.validate({"name": 123})
    td.validate({"name": "ok"})  # passes


def test_validate_array_min_max():
    td = ToolDef(
        name="x",
        handler=lambda p, w, a: {"output": "out"},
        schema={"clips": {"type": "array", "min": 2, "max": 5}},
    )
    with pytest.raises(ToolError, match="1 items"):
        td.validate({"clips": ["a"]})
    with pytest.raises(ToolError, match="6 items"):
        td.validate({"clips": ["a", "b", "c", "d", "e", "f"]})
    td.validate({"clips": ["a", "b"]})  # boundary
    td.validate({"clips": ["a", "b", "c", "d", "e"]})  # boundary


def test_validate_enum():
    td = ToolDef(
        name="x",
        handler=lambda p, w, a: {"output": "out"},
        schema={"transition": {"type": "string", "enum": ["cut", "crossfade-300"]}},
    )
    with pytest.raises(ToolError, match="must be one of"):
        td.validate({"transition": "spin"})
    td.validate({"transition": "cut"})


def test_optional_param_with_default_skipped():
    td = ToolDef(
        name="x",
        handler=lambda p, w, a: {"output": "out"},
        schema={"x": {"type": "string", "default": "hello"}},
    )
    # No error when omitted because schema declares a default.
    td.validate({})


@pytest.mark.parametrize(("kind", "valid", "invalid"), [
    ("integer", (0, 5, 10), (False, 5.0, "5", -1, 11)),
    ("number", (0, 5.5, 10), (True, "5", -0.1, 10.1, float("inf"), float("nan"), 10**400)),
])
def test_validate_numeric_types_and_inclusive_bounds(kind, valid, invalid):
    td = ToolDef("x", lambda *_: {}, {"value": {"type": kind, "min": 0, "max": 10}})
    for value in valid:
        td.validate({"value": value})
    for value in invalid:
        with pytest.raises(ToolError, match="value") as exc:
            td.validate({"value": value})
        assert exc.value.status == 400


@pytest.mark.parametrize("items", [{"type": "string"}, {}, {"properties": {"label": {"type": "string"}}}])
def test_non_record_array_item_declarations_remain_pass_through(items):
    schema = {"clips": {"type": "array", "min": 1, "items": items}}
    td = ToolDef("x", lambda *_: {}, schema)
    td.validate({"clips": ["clip"]})
