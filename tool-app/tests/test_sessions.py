"""Persistent tool sessions.

The contract is the Fal runner's (#407): a reserved session accepts one call, answers
202 at once, renews its SDK lease on /heartbeat and serves the tool's status and body
on /result. Release, lease expiry and shutdown drop the call.
"""

from __future__ import annotations

import asyncio
import json as jsonlib
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from livepeer_live_runner import artifacts
from livepeer_tool_adapter.config import AdapterConfig, ToolCapability
from livepeer_tool_adapter.lr_registrar import LrRegistrar
from livepeer_tool_adapter.proxy import ProxyServer

pytestmark = pytest.mark.asyncio


def app_job_id(name):
    return sha256(name.encode()).hexdigest()


def app_job_key(name):
    return sha256(bytes.fromhex(app_job_id(name))).digest()


def _cap(name: str, url: str, *, price_usd: float = 0) -> ToolCapability:
    cap = ToolCapability(name=name, container="fake", endpoint=f"/run/{name}", price_usd=price_usd)
    object.__setattr__(cap, "_test_url", url)
    cap.__class__ = type("TestCap", (ToolCapability,), {"container_url": property(lambda self: self._test_url)})
    return cap


def _config(tmp_path: Path, caps) -> AdapterConfig:
    return AdapterConfig(
        orch_url="http://caddy:8080", orch_secret="s", adapter_url="http://tool-app:9090",
        adapter_host="127.0.0.1", adapter_port=0, backend_timeout=10,
        capabilities=caps, shared_volume=str(tmp_path / "shared"),
    )


class FakeRegistration:
    def __init__(self, runner_id: str):
        self.runner_id = runner_id
        self.stopped: list[str] = []

    async def stop_session(self, session_id: str) -> None:
        self.stopped.append(session_id)


class Tool:
    """A fake tool container: optional delay, optional error, counts calls."""

    def __init__(self, delay: float = 0.0, error: tuple[int, str] | None = None, extra=None, *, ext="mp4"):
        self.extra = extra or {}
        self.delay, self.error = delay, error
        self.ext = ext
        self.calls = 0
        self.cancelled = 0

    async def handler(self, request: web.Request) -> web.Response:
        self.calls += 1
        body = await request.json()
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error:
            return web.json_response({"error": self.error[1]}, status=self.error[0])
        work = Path(body["work_dir"])
        work.mkdir(parents=True, exist_ok=True)
        output = work / f"out.{self.ext}"
        output.write_bytes(b"x" * 2048)
        return web.json_response({"output": output.name, "_output_abs_path": str(output),
                                  "metadata": {"format": self.ext}, **self.extra})


class Harness:
    def __init__(self, tmp_path: Path, tool: Tool | str, lease_s: float = 5.0, backend_timeout=10, *, price_usd=0):
        self.tmp_path, self.tool, self.lease_s = tmp_path, tool, lease_s
        self.backend_timeout = backend_timeout
        self.price_usd = price_usd
        self.tool_server = None

    async def __aenter__(self):
        if isinstance(self.tool, str):
            url = self.tool
        else:
            app = web.Application()
            app.router.add_post("/run/{cap}", self.tool.handler)
            self.tool_server = TestServer(app)
            await self.tool_server.start_server()
            url = str(self.tool_server.make_url("/run/ffmpeg-trim"))
        caps = [_cap("ffmpeg-trim", url, price_usd=self.price_usd), _cap("ffmpeg-loop", url)]
        config = _config(self.tmp_path, caps)
        config.backend_timeout = self.backend_timeout
        config.lr_lease_s = self.lease_s
        self.proxy = ProxyServer(config)
        self.sessions = self.proxy.sessions
        self.server = TestServer(self.proxy.app)
        await self.server.start_server()
        routes = {"runner_trim": "ffmpeg-trim", "runner_loop": "ffmpeg-loop"}
        self.sessions.standalone_offering = routes.get
        self.http = ClientSession()
        return self

    async def __aexit__(self, *_):
        await self.sessions.close()
        await self.http.close()
        await self.server.close()
        await self.proxy.stop()
        if self.tool_server:
            await self.tool_server.close()

    def reserve(self, sid: str = "s1", cap: str = "ffmpeg-trim") -> None:
        self.sessions.reserve(app_job_key(sid), cap, "runner_loop" if cap == "ffmpeg-loop" else "runner_trim")

    def headers(self, sid: str = "s1", route: str = "runner_trim") -> dict:
        return {"App-Job-Id": app_job_id(sid), "Livepeer-Runner-Route": route}

    async def call(self, method: str, path: str, *, sid: str = "s1", route: str = "runner_trim", json=None):
        async with self.http.request(method, str(self.server.make_url(path)), json=json,
                                     headers=self.headers(sid, route)) as r:
            text = await r.text()
            try:
                return r.status, jsonlib.loads(text)
            except ValueError:
                return r.status, text

    async def submit_without_session(self, body: dict):
        async with self.http.post(str(self.server.make_url("/ffmpeg-trim")), json=body) as r:
            return r.status, await r.json()

    async def wait_result(self, timeout: float = 5.0):
        async with asyncio.timeout(timeout):
            while True:
                status, body = await self.call("GET", "/result")
                if status != 202:
                    return status, body
                await asyncio.sleep(0.02)


BODY = {"params": {"source_url": "https://x/v.mp4", "start_sec": 0, "end_sec": 180}}


@pytest.mark.parametrize(("ext", "content_type"), [("mp4", "video/mp4"), ("webp", "image/webp")])
async def test_submit_answers_202_before_a_slow_tool_finishes_and_retains_artifacts(
    tmp_path, monkeypatch, ext, content_type,
):
    if ext == "webp":
        monkeypatch.setattr(artifacts, "mimetypes", SimpleNamespace(guess_type=lambda _: (None, None)))
    async with Harness(tmp_path, Tool(delay=0.4, ext=ext)) as h:
        h.reserve()
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        status, state = await h.call("POST", "/ffmpeg-trim", json=BODY)
        assert status == 202 and loop.time() - t0 < 0.3, "submission must not wait for the tool"
        assert state == {"session_id": h.sessions.jobs[app_job_key("s1")].session_id, "state": "running"}
        assert (await h.call("GET", "/result"))[0] == 202
        status, result = await h.wait_result()
        assert status == 200
        [artifact] = result["data"]["artifacts"]
        assert artifact["size_bytes"] == 2048 and artifact["content_type"] == content_type
        assert "url" not in result["data"]
        for _ in range(2):
            async with h.http.get(h.server.make_url(artifact["url"]), headers=h.headers()) as response:
                assert response.status == 200 and await response.read() == b"x" * 2048
                assert response.content_type == content_type
        assert (await h.call("GET", "/result"))[1] == result
        work_dir = h.sessions.jobs[app_job_key("s1")].backend.artifacts.work_dir
        assert work_dir.exists()
        await h.sessions.release(app_job_key("s1"))
        assert not work_dir.exists()
        assert h.tool.calls == 1  # one per call: the session ran the tool exactly once


async def test_tool_errors_keep_their_status_and_body(tmp_path):
    async with Harness(tmp_path, Tool(error=(400, "missing required param 'start_sec'"))) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        assert await h.wait_result() == (400, {"error": "missing required param 'start_sec'"})
        assert not h.sessions.jobs[app_job_key("s1")].backend.artifacts.work_dir.exists()
        assert (await h.call("GET", "/status"))[1]["state"] == "failed"


@pytest.mark.parametrize(("status", "content_type", "body", "expected"), [
    (503, "text/plain", "backend reply", (503, {"error": "tool returned 503"})),
    (503, "application/json", "backend reply", (503, {"error": "tool returned 503"})),
    (503, "application/json", '{"error": null}', (503, {"error": "tool returned 503"})),
    (503, "application/json", None, (503, {"error": "tool returned 503"})),
    (204, "text/plain", "", (502, {"error": "tool ffmpeg-trim returned 204"})),
])
async def test_reachable_backend_with_unusable_body(tmp_path, status, content_type, body, expected):
    class UnusableBodyTool(Tool):
        async def handler(self, request):
            if body is None:
                response = web.StreamResponse(status=status, headers={"Content-Type": content_type})
                await response.prepare(request)
                await asyncio.Event().wait()
                return response
            return web.Response(status=status, text=body, content_type=content_type)

    async with Harness(tmp_path, UnusableBodyTool(), backend_timeout=1) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        assert await h.wait_result() == expected
        assert not h.sessions.jobs[app_job_key("s1")].backend.artifacts.work_dir.exists()


async def test_worker_crash_discards_staged_files(tmp_path):
    class CrashedTool(Tool):
        async def handler(self, request):
            work = Path((await request.json())["work_dir"])
            scratch = work.with_name(f".ffmpeg-{work.name}")
            scratch.mkdir()
            (scratch / "partial.mp4").write_bytes(b"partial")
            request.transport.abort()
            return web.Response()

    async with Harness(tmp_path, CrashedTool()) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        status, result = await h.wait_result()
        assert status == 502 and "unreachable" in result["error"]
        assert not any((tmp_path / "shared" / ".tool-jobs").iterdir())


async def test_a_repeat_submission_is_idempotent_and_a_different_one_conflicts(tmp_path):
    async with Harness(tmp_path, Tool(delay=0.2)) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        assert (await h.call("POST", "/inference/ffmpeg-trim", json=BODY))[0] == 202
        other = {"params": {**BODY["params"], "end_sec": 5}}
        assert (await h.call("POST", "/ffmpeg-trim", json=other))[0] == 409
        await h.wait_result()
        assert h.tool.calls == 1


async def test_session_routes_require_the_registered_runner(tmp_path):
    async with Harness(tmp_path, Tool()) as h:
        h.reserve()
        assert (await h.call("POST", "/heartbeat", route="runner_other"))[0] == 404
        # A session reserved for another capability cannot run this one.
        h.reserve("s2", cap="ffmpeg-loop")
        assert (await h.call("POST", "/ffmpeg-trim", sid="s2", json=BODY))[0] == 404
        assert h.tool.calls == 0


async def test_heartbeats_keep_a_long_call_alive_past_the_lease(tmp_path):
    async with Harness(tmp_path, Tool(delay=0.5), lease_s=0.2) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        async with asyncio.timeout(3):
            while True:
                assert (await h.call("POST", "/heartbeat"))[0] == 200
                status, _ = await h.call("GET", "/result")
                if status == 200:
                    break
                await asyncio.sleep(0.05)


async def test_a_lapsed_lease_stops_the_session_and_drops_the_call(tmp_path):
    async with Harness(tmp_path, Tool(delay=5), lease_s=0.15) as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        await asyncio.sleep(0.4)  # the SDK vanished: no heartbeat
        assert app_job_key("s1") not in h.sessions.jobs
        assert (await h.call("GET", "/result"))[0] == 410
        assert h.tool.cancelled == 1, "the adapter dropped its request to the tool"
        assert not any((tmp_path / "shared" / ".tool-jobs").iterdir()), "the dropped call's work_dir is removed"


@pytest.mark.parametrize("signal", [False, True])
async def test_app_stop_cancels_a_running_call(tmp_path, monkeypatch, signal):
    monkeypatch.setenv("LR_APP_SESSION_COMPLETION", "1" if signal else "0")
    async with Harness(tmp_path, Tool(delay=5)) as h:
        headers = {"App-Job-Id": "ab" * 32, "Livepeer-Runner-Route": "runner_trim"}
        async with h.http.post(h.server.make_url("/job/stop"), headers=headers) as response:
            assert response.status == 404 and "Livepeer-Session-Complete" not in response.headers
        async with h.http.post(h.server.make_url("/ffmpeg-trim"), headers=headers, json=BODY) as response:
            assert response.status == 202 and "Livepeer-Session-Complete" not in response.headers
        async with asyncio.timeout(1):
            while not h.tool.calls:
                await asyncio.sleep(0.01)
        async with h.http.post(h.server.make_url("/job/stop"), headers=headers) as response:
            assert response.status == 204
            assert response.headers.get("Livepeer-Session-Complete") == ("now" if signal else None)
        async with asyncio.timeout(1):
            while not h.tool.cancelled:
                await asyncio.sleep(0.01)
        assert h.tool.cancelled == 1 and h.sessions.jobs == {}


async def test_a_repeated_submit_does_not_renew_the_lease(tmp_path):
    async with Harness(tmp_path, Tool(), lease_s=1.0) as h:
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        deadline = h.sessions.jobs[app_job_key("s1")].deadline
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        assert h.sessions.jobs[app_job_key("s1")].deadline == deadline


async def test_without_a_session_header_no_tool_is_started(tmp_path):
    async with Harness(tmp_path, Tool()) as h:
        status, result = await h.submit_without_session(BODY)
        assert status == 400 and "persistent session" in result["error"]
        assert h.tool.calls == 0


async def test_shutdown_stops_every_live_session(tmp_path):
    async with Harness(tmp_path, Tool(delay=5)) as h:
        h.reserve("a")
        h.reserve("b")
        await h.sessions.close()
        assert h.sessions.jobs == {}


async def test_registrar_resolves_the_offering_by_registered_route(tmp_path):
    calls = []

    async def fake_register(orch, **kw):
        calls.append(kw)
        return FakeRegistration("runner_" + kw["app"])

    caps = [_cap("ffmpeg-trim", "http://x"), _cap("ffmpeg-loop", "http://x")]
    config = _config(tmp_path, caps)
    sessions = ProxyServer(config).sessions
    reg = LrRegistrar(config, register_runner=fake_register, sessions=sessions)
    assert await reg.register() is True
    assert {kw["mode"] for kw in calls} == {"persistent"}
    assert all(kw["unit"] == "fixed" and kw["currency"] == "USD" for kw in calls)
    for registration in calls:
        app_name = registration["app"]
        assert sessions.standalone_offering(f"runner_{app_name}") == app_name
    assert sessions.jobs == {}
    await sessions.close()


async def test_session_lease_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("ORCH_URL", "http://caddy:8080")
    monkeypatch.setenv("ORCH_SECRET", "s")
    monkeypatch.setenv("ADAPTER_URL", "http://tool-app:9090")
    monkeypatch.setenv("CAPABILITIES_JSON", "[]")
    monkeypatch.delenv("LR_TOOL_LEASE_S", raising=False)
    assert AdapterConfig.from_env().lr_lease_s == 60.0
    monkeypatch.setenv("LR_TOOL_LEASE_S", "45")
    assert AdapterConfig.from_env().lr_lease_s == 45.0
    for lease in ("0", "inf", "x"):
        monkeypatch.setenv("LR_TOOL_LEASE_S", lease)
        with pytest.raises(RuntimeError, match="LR_TOOL_LEASE_S"):
            AdapterConfig.from_env()


async def test_artifacts_are_isolated_and_cannot_follow_replaced_files(tmp_path):
    async with Harness(tmp_path, Tool()) as h:
        h.reserve()
        await h.call("POST", "/ffmpeg-trim", json=BODY)
        _, result = await h.wait_result()
        url = result["data"]["artifacts"][0]["url"]
        h.reserve("other")
        assert (await h.call("GET", url, sid="other"))[0] == 404
        assert (await h.call("GET", url, route="wrong"))[0] == 404
        job = h.sessions.jobs[app_job_key("s1")]
        output = job.backend.artifacts.work_dir / "out.mp4"
        output.unlink()
        output.symlink_to(tmp_path / "private")
        (tmp_path / "private").write_bytes(b"secret")
        assert (await h.call("GET", url))[0] == 404


@pytest.mark.parametrize("output", ["/etc/passwd", "relative.mp4", "/tmp/../etc/passwd"])
async def test_tool_cannot_advertise_an_output_outside_its_directory(tmp_path, output):
    async with Harness(tmp_path, Tool(extra={"_output_abs_path": output})) as h:
        h.reserve()
        await h.call("POST", "/ffmpeg-trim", json=BODY)
        status, result = await h.wait_result()
        assert status == 502 and "invalid tool output" in result["error"]
        assert not h.sessions.jobs[app_job_key("s1")].backend.artifacts.work_dir.exists()


@pytest.mark.parametrize("prefix,expected_prefix", [("ingest/tool-edit", "ingest/tool-edit"), ("../../etc", None)])
async def test_output_prefix_and_pricing_survive_artifact_delivery(tmp_path, prefix, expected_prefix):
    tool = Tool(extra={"output_prefix": prefix, "metadata": {"units_metered": 3}})
    async with Harness(tmp_path, tool, price_usd=0.002381) as h:
        h.reserve()
        await h.call("POST", "/ffmpeg-trim", json=BODY)
        status, result = await h.wait_result()
        assert status == 200
        data = result["data"]
        assert data.get("output_prefix") == expected_prefix
        assert data["units_metered"] == 3
        assert "cost_paid_wei" not in data
        assert data["configured_fixed_price_usd"] == 0.002381


async def test_passthrough_and_metering_do_not_create_artifacts(tmp_path):
    extra = {"passthrough_url": "https://cdn.test/result.mp4", "metadata": {"units_metered": 99_999_999}}
    async with Harness(tmp_path, Tool(extra=extra)) as h:
        h.reserve()
        await h.call("POST", "/ffmpeg-trim", json=BODY)
        status, result = await h.wait_result()
        assert status == 200 and result["data"]["url"] == extra["passthrough_url"]
        assert "artifacts" not in result["data"]
        assert "configured_fixed_price_usd" not in result["data"]
        assert result["data"]["units_metered"] == 10_000
        assert not h.sessions.jobs[app_job_key("s1")].backend.artifacts.work_dir.exists()


async def test_restart_removes_abandoned_jobs_but_keeps_fetch_cache(tmp_path):
    config = _config(tmp_path, [])
    root = Path(config.shared_volume)
    orphan = root / ".tool-jobs" / "abandoned"
    orphan.mkdir(parents=True)
    (orphan / "out.mp4").write_bytes(b"old")
    cache = root / ".fetch-cache"
    cache.mkdir()
    proxy = ProxyServer(config)
    await proxy.start()
    try:
        assert not orphan.exists() and cache.exists()
    finally:
        await proxy.stop()


@pytest.fixture
def render_command(tmp_path, monkeypatch):
    import sys

    from livepeer_tool_ffmpeg import server

    child = tmp_path / "render.py"
    child.write_text("""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

marker = Path(sys.argv[1])
_, body = json.load(sys.stdin)
work_dir = Path(body["work_dir"])
if not body["params"]:
    print(json.dumps([400, {"error": "missing input"}]))
    sys.exit()

out = work_dir / "out.mp4"
out.write_bytes(b"partial")
with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as media:
    with marker.open("a") as starts:
        starts.write(f"{os.getpid()} {media.pid}\\n")
    while not marker.with_suffix(".finish").exists():
        time.sleep(0.02)
    media.terminate()
out.write_bytes(b"rendered")
print(json.dumps([200, {"output": out.name, "_output_abs_path": str(out)}]))
""")
    marker = tmp_path / "render-starts"
    monkeypatch.setattr(server, "_WORKER", [sys.executable, str(child), str(marker)])
    monkeypatch.setenv("FFMPEG_MAX_CONCURRENT_JOBS", "2")
    return marker


@pytest.fixture
def serve_ffmpeg():
    from contextlib import asynccontextmanager
    import socket

    import uvicorn
    from livepeer_tool_ffmpeg.server import app

    @asynccontextmanager
    async def serve():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        await asyncio.sleep(0.01)
                yield url, server
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, 5)

    return serve


async def _render_pids(marker):
    async with asyncio.timeout(5):
        while not marker.exists() or not marker.read_text().endswith("\n"):
            await asyncio.sleep(0.01)
    return [int(pid) for pid in marker.read_text().split()]


async def test_real_worker_http_stays_responsive_and_dispatches_once(tmp_path, render_command, serve_ffmpeg):
    async with serve_ffmpeg() as (url, _), Harness(tmp_path, f"{url}/run/ffmpeg-trim") as h:
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        await _render_pids(render_command)
        async with asyncio.timeout(3):
            async with h.http.get(url + "/health") as response:
                assert (await response.json())["status"] == "ok"
            h.reserve("unrelated")
            assert (await h.call("POST", "/ffmpeg-trim", sid="unrelated", json={}))[0] == 202
            await h.sessions.jobs[app_job_key("unrelated")].execution
            assert await h.call("GET", "/result", sid="unrelated") == (400, {"error": "missing input"})
            assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
            assert (await h.call("GET", "/result"))[0] == 202

        render_command.with_suffix(".finish").touch()
        status, body = await h.wait_result()
        assert status == 200 and body["data"]["units_metered"] == 1
        assert len(render_command.read_text().splitlines()) == 1
        [artifact] = body["data"]["artifacts"]
        async with h.http.get(h.server.make_url(artifact["url"]), headers=h.headers()) as response:
            assert response.status == 200 and await response.read() == b"rendered"
        await h.sessions.release(app_job_key("s1"))
        assert not any((tmp_path / "shared" / ".tool-jobs").iterdir())


@pytest.mark.parametrize("end", ["release", "timeout", "shutdown"])
async def test_real_worker_http_reaps_render_and_discards_files(tmp_path, render_command, serve_ffmpeg, end):
    import os

    timeout = 2 if end == "timeout" else 10
    async with (
        serve_ffmpeg() as (url, worker),
        Harness(tmp_path, f"{url}/run/ffmpeg-trim", backend_timeout=timeout) as h,
    ):
        h.reserve()
        assert (await h.call("POST", "/ffmpeg-trim", json=BODY))[0] == 202
        pids = await _render_pids(render_command)
        if end == "release":
            await h.sessions.release(app_job_key("s1"))
        elif end == "timeout":
            assert (await h.wait_result())[0] == 504
        else:
            worker.should_exit = True
            status, _ = await h.wait_result()
            assert 500 <= status < 600

        async with asyncio.timeout(4):
            for pid in pids:
                while True:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    await asyncio.sleep(0.01)
            while any((tmp_path / "shared" / ".tool-jobs").iterdir()):
                await asyncio.sleep(0.01)
        assert len(render_command.read_text().splitlines()) == 1
