"""One runner carries every fal app (LPA-819, livepeer/node >= v1.0.13), against a fake node (fake_node.py).

Run:  python -m pytest fal-app/test_multi_app_runner.py -q
"""
import asyncio
import json
import pathlib
import re
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

import multi_app_runner as mar
from fake_node import BOOTSTRAP, FakeNode
from test_fal_app import fal_app

HERE = pathlib.Path(__file__).resolve().parent
SIZE_APP = "kling-45-t2v--480p5s"
MODEL_ID = "fal-ai/kling-video/v2.5-turbo/pro/text-to-video"


def test_every_gateway_name_the_module_uses_exists_at_the_pinned_gateway():
    """A gateway bump that drops or renames one of these fails here (and in the image's import check)."""
    from livepeer_gateway.channel_reader import ChannelReader
    from livepeer_gateway.errors import LivepeerHTTPError
    from livepeer_gateway.http import post_json
    from livepeer_gateway.live_runner import LiveRunnerSessionEvent

    assert (mar.ChannelReader, mar.LivepeerHTTPError, mar.post_json, mar.LiveRunnerSessionEvent) == (
        ChannelReader, LivepeerHTTPError, post_json, LiveRunnerSessionEvent)
    LiveRunnerSessionEvent(session_id="s", event="reserved", timestamp=None, raw={}, session_token="t")
    dockerfile = (HERE / "Dockerfile").read_text()
    assert "COPY fal-app/multi_app_runner.py ./" in dockerfile
    assert "!fal-app/multi_app_runner.py" in (HERE.parent / ".dockerignore").read_text().splitlines()
    for name in ("ChannelReader", "LivepeerHTTPError", "post_json", "LiveRunnerSessionEvent"):
        assert f"import {name}" in dockerfile


def test_ci_tests_against_the_gateway_the_image_installs():
    pin = re.compile(r"livepeer-python-gateway@([0-9a-f]{40})")
    workflow = (HERE.parent / ".github" / "workflows" / "runtime-apps.yaml").read_text()
    assert pin.findall(workflow) == pin.findall((HERE / "Dockerfile").read_text())


@pytest.mark.parametrize("value, seconds", [("5s", 5.0), ("1m30s", 90.0), ("500ms", 0.5), ("2h", 7200.0),
                                            ("", 7.0), ("5", 7.0), ("5s junk", 7.0), (None, 7.0)])
def test_go_duration(value, seconds):
    assert mar.go_duration_s(value, 7.0) == seconds


def catalog_of(n):
    """n apps: a size app of kling-45-t2v plus fillers, as a fal host with size variants lists them."""
    catalog = {SIZE_APP: {"model_id": MODEL_ID, "price": 0.21, "capacity": 2}}
    for i in range(n - 1):
        catalog[f"model-{i}--{i % 7}s"] = {"model_id": f"fal-ai/model-{i}", "price": 0.01 * (i % 50 + 1)}
    return catalog


@pytest_asyncio.fixture
async def host(monkeypatch):
    submitted = []

    async def submit(model_id, **kwargs):
        submitted.append(model_id)
        raise RuntimeError("provider not reachable in this test")

    monkeypatch.setattr(fal_app.fal_client, "submit_async", submit, raising=False)
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    node = FakeNode()
    args = SimpleNamespace(orchestrator="http://orchestrator:8935/", orchSecret=BOOTSTRAP,
                           runner_url="http://fal-app:8990", price=0, capacity=1)
    app = fal_app.create_app(args, catalog_of(960), lease_s=5, runner_options=node.options())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield node, app[fal_app.RUNNER_KEY], app[fal_app.SESSIONS_KEY], client, submitted
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_960_apps_register_on_one_runner_and_are_confirmed_at_once(host):
    node, runner, *_ = host
    assert len(node.runners) == 1
    (auth1, first), (auth2, confirm) = node.heartbeats
    assert auth1 == BOOTSTRAP and len(first["apps"]) == 960 and "runner_id" not in first
    assert auth2 != BOOTSTRAP and confirm["runner_id"] == runner.runner_id
    assert len(node.listed()) == 960
    entry = next(e for e in confirm["apps"] if e["app"] == fal_app.APP_PREFIX + SIZE_APP)
    assert entry["price_info"] == {"price": 0.21, "currency": "usd", "unit": "fixed"}
    assert entry["capacity"] == 2 and entry["mode"] == "persistent" and entry["runner_url"] == "http://fal-app:8990"
    assert len(json.dumps(confirm)) < 400_000  # well under node's 1 MiB body limit: one runner, no splitting


@pytest.mark.asyncio
async def test_app_ids_stay_the_same_across_heartbeats(host):
    node, runner, *_ = host
    listed = node.listed()
    await runner.heartbeat()
    await runner.heartbeat()
    assert node.listed() == listed and len(node.heartbeats) == 4
    for _, payload in node.heartbeats[1:]:
        assert {e["app"]: e["id"] for e in payload["apps"]} == listed


@pytest.mark.asyncio
async def test_app_job_id_is_admitted_on_the_registered_route_without_o2r(host):
    node, runner, sessions, client, submitted = host
    sessions.signal_completion = True
    name = fal_app.APP_PREFIX + SIZE_APP
    app_id = node.listed()[name]
    key = "ab" * 32
    headers = {"App-Job-Id": key, "Livepeer-Runner-Route": app_id}
    assert (await client.get("/result", headers=headers)).status == 404
    assert (await client.post("/heartbeat", headers=headers)).status == 200
    assert (await client.get("/result", headers=headers)).status == 404
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p"}, headers=headers)
    assert resp.status == 202
    job, = sessions.jobs.values()
    assert job.name == name and (await resp.json())["session_id"] != key
    await job.execution
    assert submitted == [MODEL_ID]
    result = await client.get("/result", headers={"App-Job-Id": key, "Livepeer-Runner-Route": app_id})
    assert result.status >= 400 and result.headers["Livepeer-Session-Complete"] == "idle"
    await sessions.release(job.key)
    assert not node.readers and not node.stops


@pytest.mark.asyncio
async def test_other_o2r_messages_are_ignored(host):
    node, _, sessions, *_ = host
    await node.emit({"keep": "alive"})
    await node.emit({"event": "registered", "app_id": "app-3"})
    await node.emit({"event": "reserved", "app_id": "unknown", "session": "x", "session_token": "t"})
    assert not sessions.jobs


@pytest.mark.asyncio
async def test_a_runner_node_forgot_registers_again_with_the_same_ids(host, caplog):
    node, runner, *_ = host
    listed, runner_id = node.listed(), runner.runner_id
    credential = node.runners[runner_id]["credential"]
    node.forget()
    with caplog.at_level("WARNING", logger="fal-app"):
        await runner.heartbeat()
    assert "registering again" in caplog.text
    assert [auth for auth, _ in node.heartbeats[2:]] == [credential, BOOTSTRAP, node.runners[runner_id]["credential"]]
    assert node.listed() == listed and runner.runner_id == runner_id
    response = await host[3].post("/heartbeat", headers={
        "Livepeer-Session-Id": "after-restart", "Livepeer-Runner-Route": listed[fal_app.APP_PREFIX + SIZE_APP],
    })
    assert response.status == 200
    assert "after-restart" in host[2].jobs


@pytest.mark.asyncio
async def test_shutdown_unregisters_the_runner(host):
    node, runner, _, client, _ = host
    runner_id = runner.runner_id
    await client.close()
    assert node.unregistered == [runner_id] and not node.runners and not node.readers


@pytest.mark.asyncio
async def test_a_refused_registration_is_retried(monkeypatch, caplog):
    node = FakeNode()
    refusals = []

    async def post(url, payload, **kwargs):
        if len(refusals) < 2:
            refusals.append(url)
            raise mar.LivepeerHTTPError(503, url, '{"error":"runner capacity reached"}')
        return await node.post(url, payload, **kwargs)

    monkeypatch.setattr(mar, "RETRY_DELAY_S", 0.01)
    runner = mar.MultiAppRunner("http://orchestrator:8935", BOOTSTRAP, post=post, reader=node.reader)
    runner.add("storyboard/fal-a", {"runner_url": "u", "capacity": 1, "price_info": {"price": 1}}, {})
    with caplog.at_level("WARNING", logger="fal-app"):
        await runner.start()
        for _ in range(50):
            if node.listed():
                break
            await asyncio.sleep(0.01)
    try:
        assert node.listed() == {"storyboard/fal-a": runner.ids["storyboard/fal-a"]}
        assert "retrying every" in caplog.text and len(refusals) == 2
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_without_a_catalog_the_shared_app_registers(monkeypatch):
    node = FakeNode()
    args = SimpleNamespace(orchestrator="http://orchestrator:8935", orchSecret=BOOTSTRAP, runner_url="u",
                           price=0.5, capacity=4)
    client = TestClient(TestServer(fal_app.create_app(args, {}, runner_options=node.options())))
    await client.start_server()
    try:
        assert list(node.listed()) == [fal_app.APP_ID]
        assert node.prices() == {fal_app.APP_ID: 0.5}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_stopped_o2r_reader_is_read_again_when_callbacks_are_configured(caplog):
    node = FakeNode()
    runner = mar.MultiAppRunner("http://orchestrator:8935", BOOTSTRAP, **node.options())
    events = []
    name = "storyboard/fal-a"
    runner.add(name, {"runner_url": "u", "capacity": 1, "price_info": {"price": 1}}, {
        "on_session_reserve": events.append,
    })
    await runner.start()
    try:
        (url, start), = node.opened
        assert start == 0
        node.last_reader.stopped = True
        with caplog.at_level("WARNING", logger="fal-app"):
            await runner.heartbeat()
        assert node.opened == [(url, 0), (url, -2)] and "reading the channel again" in caplog.text
        await runner.heartbeat()
        assert len(node.opened) == 2
        await node.reserve(name, "after-blip")
        assert events[0].session_id == "after-blip"
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_a_failing_live_estimate_sends_the_static_entry_and_keeps_every_app(host):
    node, runner, *_ = host
    listed = node.listed()

    def broken(_name):
        raise RuntimeError("estimate failed")

    runner.live = broken
    await runner.heartbeat()
    assert node.listed() == listed
    entry = node.entry(fal_app.APP_PREFIX + SIZE_APP)
    assert entry["capacity"] == 2 and entry["status"] == "ready"


@pytest.mark.asyncio
async def test_node_session_counts_are_read_from_each_heartbeat(host):
    node, runner, *_ = host
    name = fal_app.APP_PREFIX + SIZE_APP
    await node.reserve(name, "s1")
    await runner.heartbeat()
    assert runner.sessions[name] == 1
    await node.release(name, "s1")
    await runner.heartbeat()
    assert runner.sessions[name] == 0
