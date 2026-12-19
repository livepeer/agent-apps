"""Public adapter routes never start file-producing work without a session."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from livepeer_live_runner.sessions import standalone_app_path

from livepeer_tool_adapter.config import AdapterConfig, ToolCapability
from livepeer_tool_adapter.proxy import ProxyServer

pytestmark = pytest.mark.asyncio


async def test_public_routes_require_sessions(tmp_path, monkeypatch):
    config = AdapterConfig(
        orch_url="http://orch", orch_secret="s", adapter_url="http://adapter",
        adapter_host="127.0.0.1", adapter_port=0, backend_timeout=10,
        capabilities=[ToolCapability(name="dummy", container="unreachable", endpoint="/run/dummy")],
        shared_volume=str(tmp_path),
    )
    proxy = ProxyServer(config)
    submit = AsyncMock()
    monkeypatch.setattr("livepeer_tool_adapter.proxy.submit_tool", submit)
    async with TestServer(proxy.app) as server, ClientSession() as http:
        for path in ("/dummy", "/inference/dummy"):
            async with http.post(server.make_url(path), json={}) as response:
                assert response.status == 400
                assert "persistent session" in (await response.json())["error"]
        async with http.post(server.make_url("/missing"), json={}) as response:
            assert response.status == 404
        async with http.get(server.make_url("/health")) as response:
            assert (await response.json())["status"] == "healthy"
        async with http.get(server.make_url("/capabilities")) as response:
            assert (await response.json())["capabilities"][0]["name"] == "dummy"
    submit.assert_not_called()
    assert not proxy.sessions.jobs
    assert not list(Path(tmp_path).iterdir())
    await proxy.stop()


@pytest.mark.asyncio
async def test_runner_request_without_key_does_not_dispatch_to_mcp(tmp_path, monkeypatch):
    config = AdapterConfig(
        orch_url="http://orch", orch_secret="s", adapter_url="http://adapter",
        adapter_host="127.0.0.1", adapter_port=0, backend_timeout=10,
        capabilities=[ToolCapability(name="bridge", container="unused", endpoint="/", kind="mcp")],
        shared_volume=str(tmp_path),
    )
    proxy = ProxyServer(config)
    invoke = AsyncMock(return_value=web.Response(status=204))
    monkeypatch.setattr(proxy, "_handle_mcp_inference", invoke)
    async with TestServer(proxy.app) as server, ClientSession() as http:
        async with http.post(server.make_url(standalone_app_path("bridge") + "/inference/bridge"), json={}) as reply:
            assert reply.status == 404
        invoke.assert_not_awaited()
        async with http.post(server.make_url("/inference/bridge"), json={}) as reply:
            assert reply.status == 204
        invoke.assert_awaited_once()
    await proxy.stop()
