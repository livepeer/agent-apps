"""Unit tests for ToolApp.handle — the dispatch layer."""

from __future__ import annotations

import pytest

from livepeer_tool_sdk import tool, ToolApp
from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_sdk.registry import reset_registry_for_tests


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


def _make_dummy_tool(name="dummy", schema=None):
    @tool(name, schema=schema or {})
    def fn(params, work_dir, auth):  # noqa: D401
        out = work_dir / "out.txt"
        out.write_text(f"got params={params}")
        return {"output": "out.txt", "metadata": {"size": out.stat().st_size}}

    return fn


def test_handle_routes_to_registered_tool(tmp_path):
    _make_dummy_tool()
    app = ToolApp()
    res = app.handle("dummy", {"params": {}, "work_dir": str(tmp_path), "auth": {}})
    assert res["output"] == "out.txt"
    assert "_output_abs_path" in res
    assert res["metadata"]["size"] > 0


def test_handle_unknown_tool_raises_404(tmp_path):
    _make_dummy_tool()
    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("nonexistent", {"params": {}, "work_dir": str(tmp_path)})
    assert exc.value.status == 404
    assert "nonexistent" in exc.value.message


def test_handle_missing_work_dir_raises_400(tmp_path):
    _make_dummy_tool()
    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("dummy", {"params": {}})
    assert exc.value.status == 400
    assert "work_dir" in exc.value.message


def test_handle_validates_params_before_dispatch(tmp_path):
    _make_dummy_tool(
        "needs-clips",
        schema={"clips": {"type": "array", "min": 2, "max": 5}},
    )
    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle(
            "needs-clips",
            {"params": {"clips": ["a"]}, "work_dir": str(tmp_path)},
        )
    assert exc.value.status == 400


def test_handle_rejects_output_path_outside_work_dir(tmp_path):
    @tool("escape")
    def escape(params, work_dir, auth):
        # Write to a location outside work_dir, then claim it.
        rogue = tmp_path.parent / "rogue.txt"
        rogue.write_text("x")
        return {"output": "../rogue.txt"}

    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("escape", {"params": {}, "work_dir": str(tmp_path)})
    assert "outside work_dir" in exc.value.message


def test_handle_rejects_missing_output_file(tmp_path):
    @tool("ghost")
    def ghost(params, work_dir, auth):
        # Claim a file we never wrote.
        return {"output": "phantom.txt"}

    app = ToolApp()
    with pytest.raises(ToolError, match="missing"):
        app.handle("ghost", {"params": {}, "work_dir": str(tmp_path)})


def test_handle_rejects_non_dict_result(tmp_path):
    @tool("returns-list")
    def returns_list(params, work_dir, auth):
        return ["not", "a", "dict"]  # type: ignore[return-value]

    app = ToolApp()
    with pytest.raises(ToolError, match="invalid result"):
        app.handle("returns-list", {"params": {}, "work_dir": str(tmp_path)})


def test_list_tools_returns_manifest(tmp_path):
    _make_dummy_tool("a", schema={"x": {"type": "string"}})
    _make_dummy_tool("b")
    app = ToolApp()
    manifest = app.list_tools()
    assert {m["name"] for m in manifest} == {"a", "b"}
    a = next(m for m in manifest if m["name"] == "a")
    assert a["schema"] == {"x": {"type": "string"}}


def test_explicit_tool_list_overrides_registry(tmp_path):
    """Passing tools= explicitly is sometimes useful for tests."""
    from livepeer_tool_sdk.registry import ToolDef

    _make_dummy_tool("from-decorator")
    explicit = ToolDef(
        name="explicit-only",
        handler=lambda p, w, a: {"output": "x.txt"},
    )
    app = ToolApp([explicit])
    names = {t.name for t in app.tools}
    assert names == {"explicit-only"}


def test_duplicate_explicit_tool_raises():
    from livepeer_tool_sdk.registry import ToolDef

    a = ToolDef(name="x", handler=lambda p, w, a: {"output": "x"})
    b = ToolDef(name="x", handler=lambda p, w, a: {"output": "x"})
    with pytest.raises(ValueError, match="duplicate"):
        ToolApp([a, b])


# ── CDN passthrough contract (2026-05-21) ─────────────────────────


def test_handle_accepts_passthrough_url(tmp_path):
    """CDN-style tools return a public URL directly — no file enforcement,
    no _output_abs_path. Adapter recognises passthrough_url and skips its
    own uploader."""

    @tool("cdn-fake-upload")
    def fn(params, work_dir, auth):
        return {
            "passthrough_url": "https://blob.example.com/abc123.png",
            "metadata": {"bytes_uploaded": 12345, "provider": "fake"},
        }

    app = ToolApp()
    res = app.handle(
        "cdn-fake-upload",
        {"params": {}, "work_dir": str(tmp_path), "auth": {}},
    )
    assert res["passthrough_url"] == "https://blob.example.com/abc123.png"
    assert "_output_abs_path" not in res
    assert res["metadata"]["bytes_uploaded"] == 12345


def test_handle_rejects_both_output_and_passthrough(tmp_path):
    """A tool can't return both — exactly one. Catches contract bugs early."""

    @tool("ambiguous")
    def fn(params, work_dir, auth):
        out = work_dir / "x.txt"
        out.write_text("hi")
        return {"output": "x.txt", "passthrough_url": "https://x.com/y"}

    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("ambiguous", {"params": {}, "work_dir": str(tmp_path), "auth": {}})
    assert "exactly one" in exc.value.message


def test_handle_rejects_neither_output_nor_passthrough(tmp_path):
    """A tool must return at least one shape."""

    @tool("empty")
    def fn(params, work_dir, auth):
        return {"metadata": {"size": 0}}

    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("empty", {"params": {}, "work_dir": str(tmp_path), "auth": {}})
    assert "exactly one" in exc.value.message


def test_handle_rejects_passthrough_with_non_url(tmp_path):
    """passthrough_url must be a string starting with http:// or https://."""

    @tool("bad-passthrough")
    def fn(params, work_dir, auth):
        return {"passthrough_url": "ftp://leaky.example.com/x"}

    app = ToolApp()
    with pytest.raises(ToolError) as exc:
        app.handle("bad-passthrough", {"params": {}, "work_dir": str(tmp_path), "auth": {}})
    assert "passthrough_url" in exc.value.message
