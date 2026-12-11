"""Session lifetime and provider races, with real HTTP/SSE and a fake Fal handle."""
import asyncio
import json
import logging
import sys
from inspect import isawaitable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from livepeer_live_runner import sessions as session_module

from test_fal_app import fal_app, _FalHTTPErr


class Provider:
    def __init__(self):
        self.submitting = asyncio.Event()
        self.accept = asyncio.Event()
        self.finish = asyncio.Event()
        self.cancel = AsyncMock()
        self.calls = 0
        self.submit_error = None
        self.result = {"images": [{"url": "https://fal.test/image.png"}]}

    async def submit(self, *args, **kwargs):
        self.calls += 1
        self.model_id = args[0]
        self.options = kwargs
        self.submitting.set()
        await self.accept.wait()
        if self.submit_error:
            raise self.submit_error
        return self

    async def iter_events(self, **kwargs):
        self.poll_options = kwargs
        yield SimpleNamespace(position=2, logs=[{"message": "working", "binary": b"secret"}])
        await self.finish.wait()
        yield SimpleNamespace()

    async def get(self, **kwargs):
        return self.result


class SessionClient(TestClient):
    prefix = ""

    def make_url(self, path):
        return super().make_url(self.prefix + str(path))


@pytest.fixture
def session_mode():
    return "standalone"


@pytest_asyncio.fixture
async def setup(monkeypatch, tmp_path, session_mode):
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    reg = SimpleNamespace(runner_id="r", stop_session=AsyncMock(), close=AsyncMock())
    catalog = {"model": {"model_id": "m"}, "other": {"model_id": "other"}}
    if session_mode == "managed":
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "runtime-app"))
        import entry
        monkeypatch.setattr(entry, "HERE", tmp_path)
        monkeypatch.setitem(sys.modules, "fal_app", fal_app)
        monkeypatch.setattr(fal_app, "LEASE_S", .2)
        monkeypatch.delenv("ORCH_SECRET", raising=False)
        monkeypatch.setenv("BACKEND_KIND", "fal")
        (tmp_path / "app-config.json").write_text(json.dumps({
            "fal": {"capacity": 2, "routes": [
                {"name": fal_app.APP_PREFIX + name, "path": "/" + name} for name in catalog
            ]},
        }))
        (tmp_path / "models.json").write_text(json.dumps({"models": catalog}))
        reg.runner_id = "node-route-model"
        app = entry.create_app()
    else:
        async def register_runner(*args, app, **kwargs):
            if app == fal_app.APP_PREFIX + "model":
                reg.reserve = kwargs["on_session_reserve"]
                reg.release = kwargs["on_session_release"]
                return reg
            return SimpleNamespace(runner_id="other-r", close=AsyncMock())

        args = SimpleNamespace(orchestrator="unused", orchSecret="unused", runner_url="unused", price=0, capacity=1)
        app = fal_app.create_app(args, catalog, lease_s=.2, register_runner=register_runner)

    sessions = app[fal_app.SESSIONS_KEY]
    client = SessionClient(TestServer(app), headers={"Livepeer-Session-Id": "s", "Livepeer-Runner-Route": reg.runner_id})
    await client.start_server()
    if session_mode == "managed":
        client.prefix = "/model"
        assert (await client.post("/heartbeat")).status == 200
    else:
        reserve(reg, "s")
    try:
        yield sessions, provider, reg, client
    finally:
        provider.accept.set()
        provider.finish.set()
        await client.close()


def reserve(reg, sid):
    reg.reserve(SimpleNamespace(session_id=sid))


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "moderated_batch"])
@pytest.mark.asyncio
async def test_ack_duplicate_conflict_and_result_retention(setup, batch):
    sessions, provider, reg, client = setup
    primary = "https://fal.test/image.png"
    expected = {"url": primary, "model_id": "m", "seed": 7}
    provider.result = {"video": {"url": primary}, "seed": 7}
    payload = {"model_id": "m", "prompt": "hello"}
    if batch:
        outputs = [{"url": primary}, {"url": "https://fal.test/second.png"}]
        provider.result = {
            "images": [{"url": "https://fal.test/flagged.png"}, *outputs],
            "has_nsfw_concepts": [True, False, False],
            "seed": 7,
        }
        expected["outputs"] = outputs
        payload["num_images"] = 3
    response = await asyncio.wait_for(client.post("/generate", json=payload), 0.1)
    assert response.status == 202
    assert (await client.get("/result")).status == 202
    assert (await client.post("/generate", json=payload)).status == 202
    assert (await client.post("/generate", json={**payload, "prompt": "other"})).status == 409
    provider.accept.set()
    provider.finish.set()
    await sessions.jobs["s"].execution
    if batch:
        assert provider.options["arguments"]["num_images"] == 3
    for _ in range(3):
        result = await client.get("/result")
        assert result.status == 200
        assert await result.json() == expected
    assert provider.calls == 1
    reg.stop_session.assert_not_called()
    assert "s" in sessions.jobs


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
async def test_renewal_does_not_depend_on_poll_or_viewer(setup, session_mode):
    sessions, provider, reg, client = setup
    await client.post("/generate", json={"model_id": "m"})
    provider.accept.set()
    for _ in range(5):
        await asyncio.sleep(0.08)
        assert (await client.post("/heartbeat")).status == 200
    assert "s" in sessions.jobs
    reg.stop_session.assert_not_called()
    # SDK disappearance: no heartbeat, even though status is being read.
    deadline = sessions.jobs["s"].deadline
    for _ in range(3):
        assert (await client.get("/status")).status == 200
        assert sessions.jobs["s"].deadline == deadline
        await asyncio.sleep(0.03)
    await asyncio.sleep(0.18)
    assert not sessions.jobs
    provider.cancel.assert_awaited_once()
    if session_mode == "standalone":
        reg.stop_session.assert_awaited_once_with("s")
        sessions.reserve_wait_s = .01
        assert (await client.get("/result")).status == 404
    else:
        reg.stop_session.assert_not_called()
        assert (await client.get("/result")).status == 410


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
async def test_session_and_route_isolation(setup, session_mode):
    sessions, provider, reg, client = setup
    sessions.reserve_wait_s = .01
    assert (await client.get("/status", headers={"Livepeer-Runner-Route": "wrong"})).status == 404
    if session_mode == "managed":
        client.prefix = "/other"
        response = await client.post("/generate", headers={"Livepeer-Runner-Route": "node-route-other"},
                                     json={"model_id": "other"})
        assert response.status == 404
        client.prefix = "/model"
        expected = 202
    else:
        expected = 404
    response = await client.get("/result", headers={"Livepeer-Session-Id": "different"})
    assert response.status == expected
    assert not provider.calls


@pytest.mark.asyncio
async def test_zero_app_requests_expire_from_reservation(setup):
    sessions, provider, reg, client = setup
    await asyncio.sleep(0.25)
    assert not sessions.jobs
    provider.cancel.assert_not_called()
    reg.stop_session.assert_awaited_once_with("s")


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["release", "expiry"])
async def test_session_end_during_submission_cancels_late_handle_once(setup, end):
    sessions, provider, reg, client = setup
    await client.post("/generate", json={"model_id": "m"})
    await provider.submitting.wait()
    if end == "expiry":
        await asyncio.wait_for(sessions.jobs["s"].changed.wait(), 1)
    else:
        await asyncio.gather(sessions.release("s"), sessions.release("s", stop=True))
    assert not sessions.jobs
    provider.accept.set()
    await asyncio.sleep(0.01)
    provider.cancel.assert_awaited_once()


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
async def test_shutdown_drains_a_submission_that_outlasts_the_cancel_timeout(setup, monkeypatch):
    sessions, provider, _, client = setup
    monkeypatch.setattr(fal_app, "CLEANUP_TIMEOUT_S", .01)
    await client.post("/generate", json={"model_id": "m"})
    await provider.submitting.wait()
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(.03)
    assert not closing.done()
    provider.accept.set()
    await asyncio.wait_for(closing, 1)
    provider.cancel.assert_awaited_once()
    assert not sessions.cleanups and not sessions._deferred


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.parametrize("stage", ["submitting", "deferred_cancel", "inline_cancel"])
@pytest.mark.asyncio
async def test_shutdown_bounds_provider_cleanup(setup, monkeypatch, caplog, stage):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(sessions, "shutdown_timeout_s", .05)
    cancel_requested = asyncio.Event()
    cancellation_started = asyncio.Event()
    finish_cancellation = asyncio.Event()

    async def cancel():
        cancel_requested.set()
        try:
            await asyncio.Future()
        finally:
            cancellation_started.set()
            await finish_cancellation.wait()

    provider.cancel.side_effect = cancel
    await client.post("/generate", json={"model_id": "m"})
    await provider.submitting.wait()
    job = sessions.jobs["s"]
    if stage == "inline_cancel":
        provider.accept.set()
        await job.backend.submission
        pending = sessions.release_soon("s", stop=True)
        await asyncio.wait_for(cancel_requested.wait(), 1)
    else:
        await sessions.release("s")
        pending, = sessions._deferred
    if stage == "deferred_cancel":
        provider.accept.set()

    try:
        await asyncio.wait_for(client.close(), 1)
        assert "Timed out draining session cleanup on shutdown" in caplog.text
        if stage != "submitting":
            await asyncio.wait_for(cancellation_started.wait(), 1)
            assert not pending.done()
    finally:
        finish_cancellation.set()

    await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 1)
    assert not sessions.cleanups and not sessions._deferred
    assert job.backend.submission.cancelled() == (stage == "submitting")
    assert provider.cancel.await_count == (0 if stage == "submitting" else 1)
    reg.stop_session.assert_not_called()


@pytest.mark.asyncio
async def test_cancelling_a_never_started_provider_cleanup_also_cancels_submission():
    job = fal_app.FalJob("s", {})
    job.submission = asyncio.create_task(asyncio.Event().wait())
    cleanup = await job.cancel()
    cleanup.cancel()
    await asyncio.gather(cleanup, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job.submission, 1)


@pytest.mark.asyncio
async def test_shutdown_keeps_draining_after_a_provider_submission_is_cancelled():
    sessions = session_module.Sessions(1, lambda sid, _: fal_app.FalJob(sid, {}), shutdown_timeout_s=.05)
    submissions = []
    for sid in ("cancelled", "pending"):
        sessions.reserve(sid, "model", lambda: "r")
        submission = asyncio.create_task(asyncio.Event().wait())
        sessions.jobs[sid].backend.submission = submission
        submissions.append(submission)
        await sessions.release(sid)

    closing = asyncio.create_task(sessions.close())
    await asyncio.sleep(0)  # Let shutdown capture both pending cleanups.
    submissions[0].cancel()
    await asyncio.wait_for(closing, 1)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(submissions[1], 1)


@pytest.mark.asyncio
async def test_release_wins_when_provider_result_is_ready(setup):
    sessions, provider, _, client = setup
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    stream = await client.get("/events")
    async with asyncio.timeout(1):
        while b'"position": 2' not in await stream.content.readuntil(b"\n\n"):
            pass
    job = sessions.jobs["s"]
    provider.finish.set()
    await sessions.release_soon("s")
    assert job.state == "released" and job.result is None
    events = await stream.read()
    assert b"event: released" in events and b"event: result-ready" not in events


@pytest.mark.asyncio
async def test_expiry_racing_release_and_cancellation_failure(setup):
    sessions, provider, reg, client = setup
    provider.cancel.side_effect = RuntimeError("provider unavailable")
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await asyncio.sleep(0.01)
    await asyncio.gather(sessions.release("s", stop=True), sessions.release("s"), sessions.release("s", stop=True))
    assert not sessions.jobs
    provider.cancel.assert_awaited_once()
    reg.stop_session.assert_awaited_once_with("s")


@pytest.mark.asyncio
async def test_release_after_the_provider_answered_does_not_cancel(setup):
    # LPA-363: fal answers 400 ALREADY_COMPLETED to a cancel of a finished request.
    sessions, provider, reg, client = setup
    provider.accept.set()
    provider.finish.set()
    await client.post("/generate", json={"model_id": "m"})
    await asyncio.sleep(0.01)
    assert sessions.jobs["s"].result.status == 200
    await sessions.release("s")
    provider.cancel.assert_not_called()


class _HttpxStatusErr(Exception):
    """The shape of httpx.HTTPStatusError: the status is on `.response`."""

    def __init__(self, status_code):
        super().__init__("err")
        self.response = SimpleNamespace(status_code=status_code)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_HttpxStatusErr(400), _FalHTTPErr(400, {})])
async def test_cancel_racing_completion_is_not_a_failure(setup, caplog, error):
    sessions, provider, reg, client = setup
    provider.cancel.side_effect = error
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await asyncio.sleep(0.01)
    with caplog.at_level(logging.WARNING, logger="fal-app"):
        await sessions.release("s")
    provider.cancel.assert_awaited_once()
    assert not [r for r in caplog.records if "Fal cancellation failed" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_HttpxStatusErr(404), _FalHTTPErr(500, {}), RuntimeError("down")])
async def test_other_cancel_failures_still_warn(setup, caplog, error):
    sessions, provider, reg, client = setup
    provider.cancel.side_effect = error
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await asyncio.sleep(0.01)
    with caplog.at_level(logging.WARNING, logger="fal-app"):
        await sessions.release("s")
    assert [r for r in caplog.records if "Fal cancellation failed" in r.getMessage()]


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
async def test_sse_metadata_binary_retrieval_and_disconnect(setup, monkeypatch):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(fal_app, "SSE_HEARTBEAT_S", 0.01)
    provider.result = b"\x00binary-output\xff"
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    stream = await client.get("/events")
    deadline = sessions.jobs["s"].deadline
    assert b"event: progress" in await stream.content.readuntil(b"\n\n")
    while b"event: heartbeat" not in await stream.content.readuntil(b"\n\n"):
        pass
    assert sessions.jobs["s"].deadline == deadline
    stream.close()
    for _ in range(3):
        await asyncio.sleep(0.08)
        await client.post("/heartbeat")
    assert "s" in sessions.jobs
    provider.finish.set()
    await sessions.jobs["s"].execution
    events = await (await client.get("/events")).text()
    assert "event: result-ready" in events
    metadata = json.loads(events.split("data: ")[1])
    assert metadata["result_url"] == "/result"
    assert metadata["content_type"] == "application/octet-stream"
    assert "binary-output" not in events and "binary" not in metadata.get("progress", {})
    result = await client.get("/result")
    assert result.content_type == "application/octet-stream"
    assert await result.read() == provider.result


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
async def test_legacy_model_id_uses_reserved_provider_and_keeps_retry_idempotent(setup):
    sessions, provider, _, client = setup
    sessions.jobs["s"].backend.meta["legacy_model_id"] = "legacy"
    provider.accept.set()
    provider.finish.set()

    for model_id in ("legacy", "m"):
        response = await client.post("/generate", json={"model_id": model_id, "prompt": "hello"})
        assert response.status == 202

    await sessions.jobs["s"].execution
    assert provider.calls == 1
    assert provider.model_id == "m"
    assert (await client.get("/result")).status == 200


@pytest.mark.asyncio
async def test_invalid_and_wrong_model_never_submit(setup):
    sessions, provider, reg, client = setup
    for payload in [[], {}, {"model_id": 42}, {"model_id": "other"}]:
        assert (await client.post("/generate", json=payload)).status == 400
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_client_timeout_still_cancels_late_submission(setup, monkeypatch):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(fal_app, "CLIENT_TIMEOUT_S", 0.01)
    await client.post("/generate", json={"model_id": "m"})
    await sessions.jobs["s"].execution
    assert (await client.get("/result")).status == 502
    provider.accept.set()
    await asyncio.sleep(0.01)
    provider.cancel.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status,retryable", [
    (_FalHTTPErr(504, {"X-Fal-Request-Timeout-Type": "user"}), 503, True),
    (_FalHTTPErr(504, {}), 502, False),
    (TimeoutError("provider transport timeout"), 502, False),
])
async def test_provider_errors_keep_their_response(setup, error, status, retryable):
    sessions, provider, reg, client = setup
    provider.submit_error = error
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await sessions.jobs["s"].execution
    response = await client.get("/result")
    body = await response.json()
    assert response.status == status
    assert body["model_id"] == "m"
    assert bool(body.get("retryable")) == retryable
    assert body["error"].startswith("provider_queue_timeout:") if retryable else body["error"] == str(error)


_TRAINERS = sorted({m["model_id"] for m in json.loads(fal_app._MODELS_DEFAULT.read_text())["models"].values()
                    if "train" in m["model_id"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id,media", [("fal-ai/flux/dev", True), *[(m, False) for m in _TRAINERS]])
@pytest.mark.parametrize("client_timeout", [None, 40.0])
async def test_actual_provider_timeout_arguments(setup, monkeypatch, model_id, media, client_timeout):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(fal_app, "START_TIMEOUT_S", 17.0)
    monkeypatch.setattr(fal_app, "CLIENT_TIMEOUT_S", client_timeout)
    sessions.jobs["s"].backend.meta = {"model_id": model_id}
    provider.accept.set()
    provider.finish.set()
    await client.post("/generate", json={"model_id": model_id, "source_url": "https://input.test/image.png"})
    await sessions.jobs["s"].execution
    assert provider.model_id == model_id
    assert provider.options == {"arguments": {"image_url": "https://input.test/image.png"},
                                "start_timeout": 17.0 if media else client_timeout,
                                "headers": fal_app.OBJECT_LIFECYCLE_HEADERS}
    assert provider.poll_options == {"with_logs": True, "interval": 1.0}


@pytest.mark.parametrize("session_mode", ["standalone", "managed"])
@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["release", "expiry", "deadline"])
async def test_session_ending_during_body_read_cannot_start_generation(setup, monkeypatch, end):
    sessions, provider, reg, client = setup
    reading, resume = asyncio.Event(), asyncio.Event()
    original_json = web.Request.json
    async def delayed_json(request, *args, **kwargs):
        reading.set()
        await resume.wait()
        return await original_json(request, *args, **kwargs)
    monkeypatch.setattr(web.Request, "json", delayed_json)
    job = sessions.jobs["s"]
    request = asyncio.create_task(client.post("/generate", json={"model_id": "m"}))
    await asyncio.wait_for(reading.wait(), 1)
    if end == "release":
        await sessions.release("s")
    elif end == "expiry":
        await asyncio.wait_for(job.changed.wait(), 1)
    else:
        # The lease timer need not have run yet when the body becomes readable.
        job.deadline = asyncio.get_running_loop().time() - 1
    resume.set()
    assert (await request).status == 410
    assert job.execution is None
    assert provider.calls == 0
    await sessions.release("s")
    assert not sessions.jobs and job.state == "released"


@pytest.mark.asyncio
async def test_registered_release_callback_does_not_delay_the_next_reserves(setup):
    sessions, _, reg, client = setup
    sessions.lease_s = 60
    sessions.renew(sessions.jobs["s"])
    sessions.reserve_wait_s = .3
    unblock = asyncio.Event()
    cancel = AsyncMock(side_effect=unblock.wait)
    old = [f"old{i}" for i in range(10)]
    new = [f"new{i}" for i in range(5)]
    for sid in old:
        reserve(reg, sid)
        sessions.jobs[sid].backend.handle = SimpleNamespace(cancel=cancel)

    async def read_events():
        # The gateway awaits each callback before delivering the next event.
        for callback, ids in ((reg.release, old), (reg.reserve, new)):
            for sid in ids:
                result = callback(SimpleNamespace(session_id=sid))
                if isawaitable(result):
                    await result

    reader = asyncio.create_task(read_events())
    try:
        responses = await asyncio.gather(*(
            client.post("/heartbeat", headers={"Livepeer-Session-Id": sid}) for sid in new
        ))
        assert [response.status for response in responses] == [200] * len(new)
        assert not any(sid in sessions.jobs for sid in old)
        assert len(sessions.cleanups) == len(old)
        reg.stop_session.assert_not_called()
    finally:
        unblock.set()
        await reader
        await asyncio.gather(*sessions.cleanups)
    assert cancel.await_count == len(old)


def _reserve_wait_records(caplog):
    return [r for r in caplog.records if r.name == "fal-app" and "reserve_wait_ms=" in r.getMessage()]


@pytest.mark.parametrize("warn_ms,level", [(5000, "INFO"), (20, "WARNING")])
@pytest.mark.asyncio
async def test_late_reserve_event_logs_reserve_wait_ms(setup, caplog, warn_ms, level):
    sessions, _, reg, client = setup
    sessions.lease_s = 60
    sessions.reserve_wait_s = 1.0
    sessions.reserve_warn_ms = warn_ms
    caplog.set_level("INFO", logger="fal-app")

    async def late_reserve():
        await asyncio.sleep(.05)
        reserve(reg, "late")

    reserving = asyncio.create_task(late_reserve())
    payload = {"model_id": "m", "prompt": "private-prompt"}
    response = await client.post("/generate", json=payload, headers={"Livepeer-Session-Id": "late"})
    await reserving
    assert response.status == 202
    [record] = _reserve_wait_records(caplog)
    message = record.getMessage()
    assert record.levelname == level and "session=late" in message
    wait_ms = int(message.split("reserve_wait_ms=")[1].split()[0])
    assert 40 <= wait_ms < 1000
    assert "private-prompt" not in caplog.text


@pytest.mark.asyncio
async def test_reserve_wait_timeout_logs_and_still_404s(setup, monkeypatch, caplog):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(sessions, "reserve_wait_s", 0.05)
    caplog.set_level("INFO", logger="fal-app")
    response = await client.post("/heartbeat", headers={"Livepeer-Session-Id": "never"})
    assert response.status == 404
    [record] = _reserve_wait_records(caplog)
    assert record.levelname == "WARNING"
    assert "session=never" in record.getMessage() and "not found" in record.getMessage()


@pytest.mark.asyncio
async def test_known_session_requests_do_not_log_a_reserve_wait(setup, caplog):
    # Heartbeats and /result polls of a registered session do not wait, so they log nothing.
    sessions, provider, reg, client = setup
    caplog.set_level("INFO", logger="fal-app")
    assert (await client.post("/heartbeat")).status == 200
    assert _reserve_wait_records(caplog) == []


class InProgress(SimpleNamespace):
    """Named like fal_client's status class: _execute reads type(update).__name__."""


class Completed(SimpleNamespace):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("ran,late,status,prefix", [
    # LPA-506 (staging 2026-11-15, fal request 01a1dcb2): fal polled 202 for 20.5 min, reported the request in progress,
    # then answered the result with its start-timeout 504 and billed $0.2028. It ran, so it is not "not billed".
    (True, False, 502, "provider_failed_after_start:"),
    # A start-timeout 504 long after the start deadline: fal re-queued a request that had already run.
    (False, True, 502, "provider_failed_after_start:"),
    # The real start timeout: never in progress, inside the deadline. Cancelled before processing; still retryable.
    (False, False, 503, "provider_queue_timeout:"),
])
async def test_start_timeout_after_the_request_ran_is_not_reported_unbilled(setup, monkeypatch, ran, late, status, prefix):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(fal_app, "START_TIMEOUT_S", 0.05)
    monkeypatch.setattr(fal_app, "START_TIMEOUT_GRACE_S", 0.05)

    async def events(**kwargs):
        if ran:
            yield InProgress(logs=[])
        if late:
            await asyncio.sleep(0.15)
        yield Completed(logs=[])

    async def get(**kwargs):
        raise _FalHTTPErr(504, {"X-Fal-Request-Timeout-Type": "user"})

    provider.iter_events = events
    provider.get = get
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await sessions.jobs["s"].execution
    response = await client.get("/result")
    body = await response.json()
    assert response.status == status
    assert body["error"].startswith(prefix)
    assert bool(body.get("retryable")) == (status == 503)
    if status == 502:
        assert "not billed" not in body["error"]
        assert "may have been billed" in body["error"]


# LPA-506 run 2 (staging 2026-11-15, fal request 01a1dd10-9cc9-7af0-b3aa-b4cfa100e80a): Wan sat Queued for 241 s and
# fal-app's 240 s start timeout cut it. The network pays its fixed per-call price when the session is reserved, so the
# Agent's retry paid it twice ($0.1926 + $0.2017 against a $0.2227 charge). Wan's measured queue is 338-371 s.
@pytest.mark.asyncio
@pytest.mark.parametrize("meta,expected", [
    ({"model_id": "fal-ai/wan-vace-14b/outpainting", "start_timeout_s": 560}, 560.0),
    ({"model_id": "fal-ai/flux/dev"}, 17.0),
])
async def test_a_model_can_wait_longer_in_the_provider_queue(setup, monkeypatch, meta, expected):
    sessions, provider, reg, client = setup
    monkeypatch.setattr(fal_app, "START_TIMEOUT_S", 17.0)
    sessions.jobs["s"].backend.meta = meta
    provider.accept.set()
    provider.finish.set()
    await client.post("/generate", json={"model_id": meta["model_id"], "source_url": "https://input.test/v.mp4"})
    await sessions.jobs["s"].execution
    assert provider.options["start_timeout"] == expected


def test_the_queue_timeout_answer_names_the_timeout_that_applied():
    assert "within 560s" in fal_app.start_timeout_response("fal-ai/wan-vace-14b/outpainting", 560.0)["error"]


@pytest.mark.parametrize("bad", [0, -1, "600", True, float("nan"), 561])
def test_a_bad_or_too_long_model_start_timeout_falls_back_to_the_default(bad):
    assert fal_app.start_timeout_for("fal-ai/x", {"start_timeout_s": bad}) == fal_app.START_TIMEOUT_S


def test_every_catalog_start_timeout_answers_inside_the_sdk_hop():
    """The SDK cuts the Live Runner hop at max(600, timeout); a queue answer must arrive before that with room to render."""
    models = json.loads(fal_app._MODELS_DEFAULT.read_text())["models"]
    timeouts = {k: m["start_timeout_s"] for k, m in models.items() if "start_timeout_s" in m}
    assert timeouts.get("wan-vace-outpaint") == 560
    assert all(fal_app.start_timeout_for(models[k]["model_id"], models[k]) == float(v) for k, v in timeouts.items())


class _FalRejection(Exception):
    """Shaped like fal_client.FalClientHTTPError: str() is fal's `detail` list."""

    def __init__(self, status_code, detail, headers=None):
        super().__init__(str(detail))
        self.status_code = status_code
        self.response_headers = headers or {}


# fal's actual answer, reproduced 2026-11-16 against bytedance/seedance-2.5/image-to-video with a
# people-free Mount Fuji sunset: HTTP 422 in ~5s, x-fal-billable-units: 0. The runner used to turn
# it into a 502, which the SDK then filed as a node fault.
_CONTENT_POLICY = [{
    "loc": ["body", "image_url"],
    "msg": "The images or videos provided may contain likenesses of real people or other private "
           "information that cannot be processed.",
    "type": "content_policy_violation",
    "ctx": {"extra_info": {"reason": "partner_validation_failed"}},
    "categories": ["model_moderated"],
}]


@pytest.mark.asyncio
async def test_a_provider_refusal_of_the_input_stays_a_422(setup):
    sessions, provider, reg, client = setup
    provider.submit_error = _FalRejection(422, _CONTENT_POLICY, {"x-fal-billable-units": "0"})
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await sessions.jobs["s"].execution
    response = await client.get("/result")
    body = await response.json()
    assert response.status == 422
    assert body["model_id"] == "m"
    assert body["retryable"] is False
    assert body["error"].startswith("provider_rejected_input: m ")
    assert "content_policy_violation" in body["error"]
    assert body["provider_billable_units"] == "0"
    assert sessions.jobs["s"].state == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
async def test_other_provider_http_errors_are_still_a_502(setup, caplog, status):
    """Only 422 (fal's input validation) is the caller's input. A 401/403 is OUR key, a 429 our
    rate limit: those stay gateway failures and must not be reported as a bad input."""
    sessions, provider, reg, client = setup
    provider.submit_error = _FalRejection(status, "private-detail", {"X-Fal-Request-Id": "fal-submit"})
    provider.accept.set()
    await client.post("/generate", json={"model_id": "m"})
    await sessions.jobs["s"].execution
    for _ in range(3):
        response = await client.get("/result")
        assert response.status == 502
        assert (await response.json())["error"] == "private-detail"
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "fal-app"]
    assert events == [{"event": "fal_job_failed", "model_id": "m", "session_id": "s",
                       "fal_request_id": "fal-submit", "error_category": "_FalRejection", "upstream_status": status}]
    assert "private-detail" not in caplog.text


# LPA-527: every submit asks fal to keep the result for FAL_OUTPUT_TTL_S (30 days by default), the fleet bucket's
# retention, instead of fal's unpublished account default. The SDK falls back to this URL when it cannot copy it.
@pytest.mark.asyncio
async def test_every_submit_asks_fal_to_keep_the_result_30_days(setup):
    sessions, provider, reg, client = setup
    sessions.jobs["s"].backend.meta = {"model_id": "fal-ai/flux/dev"}
    provider.accept.set()
    provider.finish.set()
    await client.post("/generate", json={"model_id": "fal-ai/flux/dev", "source_url": "https://input.test/image.png"})
    await sessions.jobs["s"].execution
    header = provider.options["headers"]["X-Fal-Object-Lifecycle-Preference"]
    assert json.loads(header) == {"expiration_duration_seconds": 2_592_000}
    assert provider.options["headers"] is not fal_app.OBJECT_LIFECYCLE_HEADERS  # fal-client mutates what it gets


def test_a_bad_output_ttl_fails_the_boot(monkeypatch):
    for bad in ("soon", "3600", "-1"):
        monkeypatch.setenv("FAL_OUTPUT_TTL_S", bad)
        with pytest.raises(SystemExit):
            fal_app._env_seconds("FAL_OUTPUT_TTL_S", 2_592_000.0, 86_399.0)


def test_the_installed_fal_client_accepts_submit_headers():
    import inspect

    real = getattr(fal_app.fal_client, "AsyncClient", None)
    if real is None or not hasattr(real, "submit"):
        pytest.skip("fal-client is stubbed in this environment; checked against fal-client 1.0.3 by hand (LPA-527)")
    assert "headers" in inspect.signature(real.submit).parameters
