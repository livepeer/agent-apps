"""Unit tests for mcp_bridge helpers — host slug, key resolution,
job_id / status extraction, and the polling envelope.

The polling helper is exercised with a fake ClientSession so we
don't need a real MCP server.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from livepeer_tool_adapter.mcp_bridge import (
    McpBridgeError,
    _extract_job_id,
    _extract_status,
    _host_slug,
    _server_env_key,
    poll_until_terminal,
    resolve_upstream_key,
)


# ─────────────────────────────────────────────────────────────────
# host_slug / env_key (cheap; cover the corner cases)
# ─────────────────────────────────────────────────────────────────


def test_host_slug_strips_port_and_path():
    assert _host_slug("https://cloud.comfy.org/mcp") == "cloud.comfy.org"
    assert _host_slug("https://cloud.comfy.org:8080/mcp") == "cloud.comfy.org"
    assert _host_slug("http://example.com/api") == "example.com"


def test_env_key_uppercases_and_dotted_to_underscore():
    assert _server_env_key("https://cloud.comfy.org/mcp") == "MCP_CLOUD_COMFY_ORG_KEY"
    assert _server_env_key("https://my-server.example.io/mcp") == "MCP_MY_SERVER_EXAMPLE_IO_KEY"


# ─────────────────────────────────────────────────────────────────
# extract_status — three response shapes
# ─────────────────────────────────────────────────────────────────


def test_extract_status_direct_field():
    s, inner = _extract_status({"status": "running", "progress": 0.42})
    assert s == "running"
    assert inner["progress"] == 0.42


def test_extract_status_uppercase_normalised():
    s, _ = _extract_status({"status": "SUCCESS"})
    assert s == "success"


def test_extract_status_mcp_spec_text_wrap():
    """MCP spec wraps tool results in content[0].text containing JSON."""
    s, inner = _extract_status({
        "content": [{"type": "text", "text": '{"status": "running", "elapsed": 12}'}],
    })
    assert s == "running"
    assert inner["elapsed"] == 12


def test_extract_status_nested_result():
    s, _ = _extract_status({"result": {"status": "completed"}})
    assert s == "completed"


def test_extract_status_missing_returns_none():
    s, _ = _extract_status({"unrelated": "data"})
    assert s is None


def test_extract_status_non_string_returns_none():
    """A numeric status code is not yet supported — caller treats
    None as 'no status to read' and returns the response inline."""
    s, _ = _extract_status({"status": 200})
    assert s is None


# ─────────────────────────────────────────────────────────────────
# extract_job_id — same three shapes
# ─────────────────────────────────────────────────────────────────


def test_extract_job_id_direct_field():
    assert _extract_job_id({"job_id": "abc-123"}) == "abc-123"


def test_extract_job_id_alternate_field_names():
    assert _extract_job_id({"id": "x"}) == "x"
    assert _extract_job_id({"task_id": "t1"}) == "t1"
    assert _extract_job_id({"request_id": "r"}) == "r"


def test_extract_job_id_mcp_spec_text_wrap():
    out = _extract_job_id({
        "content": [{"type": "text", "text": '{"job_id": "wrapped"}'}],
    })
    assert out == "wrapped"


def test_extract_job_id_nested_result():
    assert _extract_job_id({"result": {"job_id": "nested-id"}}) == "nested-id"


def test_extract_job_id_missing_returns_none():
    assert _extract_job_id({"unrelated": "data"}) is None


def test_extract_job_id_empty_string_treated_as_missing():
    assert _extract_job_id({"job_id": ""}) is None


# ─────────────────────────────────────────────────────────────────
# resolve_upstream_key priority — header beats env beats None
# ─────────────────────────────────────────────────────────────────


def test_resolve_key_prefers_header():
    """Header on the inbound request takes precedence over env var."""
    from aiohttp.test_utils import make_mocked_request

    req = make_mocked_request(
        "POST",
        "/inference/x",
        headers={"X-MCP-Key-cloud.comfy.org": "user-supplied-key"},
    )
    with patch.dict("os.environ", {"MCP_CLOUD_COMFY_ORG_KEY": "operator-key"}):
        assert resolve_upstream_key("https://cloud.comfy.org/mcp", req) == "user-supplied-key"


def test_resolve_key_falls_back_to_env():
    from aiohttp.test_utils import make_mocked_request

    req = make_mocked_request("POST", "/inference/x", headers={})
    with patch.dict("os.environ", {"MCP_CLOUD_COMFY_ORG_KEY": "operator-key"}, clear=False):
        assert resolve_upstream_key("https://cloud.comfy.org/mcp", req) == "operator-key"


def test_resolve_key_none_when_neither():
    from aiohttp.test_utils import make_mocked_request

    req = make_mocked_request("POST", "/inference/x", headers={})
    with patch.dict("os.environ", {}, clear=True):
        assert resolve_upstream_key("https://cloud.comfy.org/mcp", req) is None


# ─────────────────────────────────────────────────────────────────
# poll_until_terminal — using a fake invoke_mcp to avoid real I/O
# ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_poll_until_terminal_returns_on_success():
    """Polls until status is terminal, returns the final response."""
    calls = []
    responses = [
        {"status": "pending"},
        {"status": "running"},
        {"status": "running"},
        {"status": "success", "output": "https://example.com/x.png"},
    ]

    async def fake_invoke(*args, **kwargs):
        calls.append(args[2])  # tool name
        return responses.pop(0)

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        result = await poll_until_terminal(
            session=None,  # ignored by fake
            mcp_server="https://cloud.comfy.org/mcp",
            mcp_poll_tool="get_job_status",
            poll_params={"job_id": "j1"},
            key="k",
            interval_s=0,  # no sleep in tests
            timeout_s=10,
        )
    assert result["output"] == "https://example.com/x.png"
    assert len(calls) == 4
    assert all(c == "get_job_status" for c in calls)


@pytest.mark.asyncio
async def test_poll_until_terminal_raises_on_failure_status():
    """Status=failed terminates polling with an McpBridgeError."""
    responses = [
        {"status": "running"},
        {"status": "failed", "error_message": "VRAM exhausted"},
    ]

    async def fake_invoke(*args, **kwargs):
        return responses.pop(0)

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        with pytest.raises(McpBridgeError, match="failed"):
            await poll_until_terminal(
                session=None,
                mcp_server="https://cloud.comfy.org/mcp",
                mcp_poll_tool="get_job_status",
                poll_params={"job_id": "j2"},
                key="k",
                interval_s=0,
                timeout_s=10,
            )


@pytest.mark.asyncio
async def test_poll_until_terminal_raises_on_timeout():
    """Loops forever in 'running' → eventually times out."""

    async def fake_invoke(*args, **kwargs):
        return {"status": "running"}

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        with pytest.raises(McpBridgeError, match="did not reach terminal"):
            await poll_until_terminal(
                session=None,
                mcp_server="https://cloud.comfy.org/mcp",
                mcp_poll_tool="get_job_status",
                poll_params={"job_id": "j3"},
                key="k",
                interval_s=0,
                timeout_s=0.05,  # 50ms cap; will exceed on first sleep
            )


@pytest.mark.asyncio
async def test_poll_until_terminal_retries_transient_failures():
    """Two transient errors then success — should NOT raise."""
    call_count = [0]

    async def fake_invoke(*args, **kwargs):
        call_count[0] += 1
        if call_count[0] <= 2:
            raise McpBridgeError("transient network blip")
        return {"status": "success", "output": "ok"}

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        result = await poll_until_terminal(
            session=None,
            mcp_server="https://cloud.comfy.org/mcp",
            mcp_poll_tool="get_job_status",
            poll_params={"job_id": "j4"},
            key="k",
            interval_s=0,
            timeout_s=10,
        )
    assert result["output"] == "ok"
    assert call_count[0] == 3


@pytest.mark.asyncio
async def test_poll_until_terminal_gives_up_after_three_failures():
    """Three consecutive transient errors → bail."""

    async def fake_invoke(*args, **kwargs):
        raise McpBridgeError("persistent failure")

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        with pytest.raises(McpBridgeError, match="3 consecutive"):
            await poll_until_terminal(
                session=None,
                mcp_server="https://cloud.comfy.org/mcp",
                mcp_poll_tool="get_job_status",
                poll_params={"job_id": "j5"},
                key="k",
                interval_s=0,
                timeout_s=60,
            )


@pytest.mark.asyncio
async def test_poll_until_terminal_inline_result_no_status():
    """If the poll response has no status field, treat as inline final
    result. Lets simple MCPs that don't model status work too."""

    async def fake_invoke(*args, **kwargs):
        return {"data": "inline result", "no_status_field": True}

    with patch("livepeer_tool_adapter.mcp_bridge.invoke_mcp", new=fake_invoke):
        result = await poll_until_terminal(
            session=None,
            mcp_server="https://cloud.comfy.org/mcp",
            mcp_poll_tool="get_job_status",
            poll_params={"job_id": "j6"},
            key="k",
            interval_s=0,
            timeout_s=10,
        )
    assert result["data"] == "inline result"
