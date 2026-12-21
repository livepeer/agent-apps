"""Persistent tool runner registration and cleanup."""

from __future__ import annotations

from pathlib import Path

import pytest

from livepeer_live_runner.sessions import standalone_app_path

from livepeer_tool_adapter.config import AdapterConfig, ToolCapability
from livepeer_tool_adapter.lr_registrar import LrRegistrar

pytestmark = pytest.mark.asyncio


def _cap(name: str, **kw) -> ToolCapability:
    return ToolCapability(name=name, container="fake", endpoint=f"/run/{name}", **kw)


def _registrar(tmp_path: Path, caps: list[ToolCapability], register_runner) -> LrRegistrar:
    config = AdapterConfig(
        orch_url="https://orchestrator:8935",
        orch_secret="s",
        adapter_url="http://tool-adapter:9090",
        adapter_host="127.0.0.1",
        adapter_port=0,
        backend_timeout=10,
        capabilities=caps,
        shared_volume=str(tmp_path / "shared"),
    )
    return LrRegistrar(config, register_runner=register_runner)


class _Handle:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


async def test_registrar_registers_one_runner_app_per_tool_capability(tmp_path):
    calls = []

    async def fake_register(orch, **kw):
        calls.append((orch, kw))
        return _Handle()

    mcp = _cap("mcp-thing", kind="mcp")
    caps = [_cap("ffmpeg-trim", capacity=2, price_per_unit=7, price_usd=0.002381), _cap("ffprobe-info"), mcp]
    reg = _registrar(tmp_path, caps, fake_register)
    assert await reg.register() is True
    assert reg.registered == ["ffmpeg-trim", "ffprobe-info"]
    by_app = {kw["app"]: (orch, kw) for orch, kw in calls}
    orch, kw = by_app["ffmpeg-trim"]
    assert orch == "https://orchestrator:8935"
    assert {name: data["runner_url"] for name, (_, data) in by_app.items()} == {
        name: "http://tool-adapter:9090" + standalone_app_path(name)
        for name in ("ffmpeg-trim", "ffprobe-info")
    }
    assert kw["mode"] == "persistent" and kw["capacity"] == 2
    # The catalogue price per call (LPA-279) in the unit Livepeer Node accepts; price_per_unit is ignored.
    assert kw["price"] == 0.002381 and kw["currency"] == "USD" and kw["unit"] == "fixed"
    assert by_app["ffprobe-info"][1]["price"] == 0.0
    assert kw["secret"] == "s"
    # a second pass registers nothing new
    n = len(calls)
    assert await reg.register() is True and len(calls) == n


async def test_registrar_retries_only_the_capabilities_that_failed(tmp_path):
    attempts: dict[str, int] = {}

    async def flaky(orch, **kw):
        app = kw["app"]
        attempts[app] = attempts.get(app, 0) + 1
        if app == "b" and attempts[app] == 1:
            raise RuntimeError("orch not ready")
        return _Handle()

    reg = _registrar(tmp_path, [_cap("a"), _cap("b")], flaky)
    assert await reg.register() is False
    assert await reg.register() is True
    assert attempts == {"a": 1, "b": 2}


async def test_registrar_close_closes_every_handle(tmp_path):
    handles = []

    async def fake_register(orch, **kw):
        h = _Handle()
        handles.append(h)
        return h

    reg = _registrar(tmp_path, [_cap("a"), _cap("b")], fake_register)
    await reg.register()
    await reg.close()
    assert all(h.closed for h in handles) and reg.registered == []
