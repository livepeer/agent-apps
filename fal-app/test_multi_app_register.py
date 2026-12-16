"""Many apps per runner (livepeer/node v1.0.7+ multi-app heartbeats).

A fal host registers every catalog app through a few runners instead of one runner each, so it is not capped by
the node's 256 runners. These tests drive the real gateway registration (livepeer_gateway.live_runner_apps)
against a fake orchestrator that follows node v1.0.13's heartbeat rules (orchestrator/registry.go Heartbeat).
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

import app as fal_app

live_runner_apps = pytest.importorskip("livepeer_gateway.live_runner_apps")

HERE = pathlib.Path(__file__).resolve().parent
ORCH = "http://node:8935"
SECRET = "orch-secret"
NODE_MAX_CONTROL_BODY = 1 << 20  # orchestrator/http.go maxControlBody
_SCALAR = {"app", "runner_url", "openapi_url", "mode", "proxy", "capacity", "price_info", "status", "metadata", "gpu",
           "session_ids"}


class FakeNode:
    """Node v1.0.13 runner registry: credentials, seq, 256 runners, 1,024 apps per runner and per orchestrator."""

    def __init__(self, *, max_apps=1024, max_apps_per_runner=1024, legacy=False):
        self.max_apps, self.max_apps_per_runner, self.legacy = max_apps, max_apps_per_runner, legacy
        self.runners: dict[str, dict] = {}
        self.bodies: list[int] = []
        self.unregistered: list[str] = []
        self.n = 0

    @property
    def app_count(self):
        return sum(len(r["apps"]) for r in self.runners.values())

    def _err(self, url, status, error, **extra):
        return live_runner_apps.LivepeerHTTPError(status, url, json.dumps({"error": error, **extra}))

    async def post_json(self, url, payload, *, headers, timeout):
        body = json.dumps(payload).encode()
        self.bodies.append(len(body))
        if len(body) > NODE_MAX_CONTROL_BODY:
            raise self._err(url, 400, "invalid heartbeat JSON")
        if self.legacy:
            raise self._err(url, 400, "app and capacity between 1 and 10000 are required")
        assert not (_SCALAR & set(payload)), "apps cannot be mixed with scalar fields"
        apps = payload["apps"]
        if len(apps) > self.max_apps_per_runner:
            raise self._err(url, 400, "too many apps in heartbeat")
        auth = headers["Authorization"]
        current = self.runners.get(payload.get("runner_id", ""))
        resp: dict[str, Any] = {"heartbeat_interval": "1h", "heartbeat_ttl": "30s"}
        if current is None:
            if auth != SECRET:
                raise self._err(url, 401, "invalid runner credential")
            self.n += 1
            current = {"id": payload.get("runner_id") or f"app-r{self.n}", "cred": f"c{self.n}", "seq": None, "apps": {}}
            resp["heartbeat_secret"] = current["cred"]
            confirm = False
        else:
            if auth != current["cred"]:
                raise self._err(url, 401, "invalid runner credential")
            if current["seq"] is not None and (payload.get("seq") is None or payload["seq"] <= current["seq"]):
                raise self._err(url, 409, "seq must increase after owner opt-in", seq=current["seq"])
            confirm = True
        if self.app_count - len(current["apps"]) + len(apps) > self.max_apps:
            raise self._err(url, 503, "app capacity reached")
        if confirm:
            current["seq"] = payload["seq"]
        self.runners[current["id"]] = current
        ids = []
        for entry in apps:
            self.n += 1
            ids.append(entry.get("id") or f"app-{self.n:06d}")
        current["apps"] = dict(zip(ids, apps, strict=True))
        resp.update(runner_id=current["id"], apps=[{"id": i, "status": "ready", "session_ids": []} for i in ids])
        return resp

    async def post_empty(self, url, *, headers, timeout):
        rid = url.rsplit("/runners/", 1)[1].removesuffix("/unregister")
        current = self.runners.get(rid)
        if current is None:
            raise self._err(url, 404, "runner not found")
        if headers.get("Authorization") != current["cred"]:
            raise self._err(url, 401, "invalid runner credential")
        del self.runners[rid]
        self.unregistered.append(rid)

    def patch(self):
        return mock.patch.multiple(live_runner_apps, post_json=self.post_json, _post_empty=self.post_empty)


def _real_catalog():
    return fal_app.with_variants(fal_app._load_models(str(HERE / "models.json")), True)


def _catalog(n: int) -> dict:
    """`n` apps built from the real models.json entries (every size variant), with variant-length names."""
    real = _real_catalog()
    out = dict(real)
    items = list(real.items())
    i = 0
    while len(out) < n:
        name, meta = items[i % len(items)]
        out[f"{name}--copy{i}"] = dict(meta)
        i += 1
    return dict(list(out.items())[:n])


def _args(tmp_path, **kw):
    return SimpleNamespace(orchestrator=ORCH, orchSecret=SECRET, runner_url="http://fal-app:8990", price=0,
                           capacity=4, state_file=str(tmp_path / "runners.json"), **kw)


async def _start(app):
    for cb in app.on_startup:
        await cb(app)


async def _cleanup(app):
    for cb in app.on_shutdown:
        await cb(app)
    for cb in app.on_cleanup:
        await cb(app)


async def _crash(app):
    """The process dies: its heartbeat tasks stop, nothing is unregistered, and the OS drops its state-file lock."""
    import os

    group = app[fal_app.REGISTRATION_KEY].group
    fd, group._state_lock, group._state_path = group._state_lock, None, None
    if isinstance(fd, int):
        os.close(fd)
    me = asyncio.current_task()
    for task in asyncio.all_tasks():
        if task is not me:
            task.cancel()
    await asyncio.sleep(0)


# --- order ------------------------------------------------------------------------------------------------------

def test_registration_order_puts_base_apps_first_then_the_cheapest_rungs():
    catalog = {
        "a": {"price": 1}, "b": {"price": 1},
        "a--big": {"price": 3, "variant_of": "a"}, "a--mid": {"price": 2, "variant_of": "a"},
        "b--mid": {"price": 2, "variant_of": "b"},
    }
    assert fal_app.registration_order(catalog) == ["a", "b", "a--mid", "b--mid", "a--big"]


def test_registration_order_keeps_every_real_app_once():
    catalog = _real_catalog()
    order = fal_app.registration_order(catalog)
    assert sorted(order) == sorted(catalog)
    bases = [n for n, m in catalog.items() if not m.get("variant_of")]
    assert order[:len(bases)] == bases


# --- grouping and body size -------------------------------------------------------------------------------------

def _specs(catalog, capacity=4):
    from livepeer_gateway.live_runner import LiveRunnerPriceInfo

    return [live_runner_apps.LiveRunnerApp(app=fal_app.APP_PREFIX + n, runner_url="http://fal-app:8990",
                                           price_info=LiveRunnerPriceInfo(m.get("price") or 0, "usd", "fixed"),
                                           capacity=capacity)
            for n, m in catalog.items()]


@pytest.mark.parametrize(("per_runner", "runners"), [(512, 2), (1024, 2)])
def test_860_apps_need_the_expected_number_of_runners(per_runner, runners):
    batches = live_runner_apps.plan_runner_batches(_specs(_catalog(860)), max_apps_per_runner=per_runner)
    assert len(batches) == runners
    assert sum(map(len, batches)) == 860


def test_a_full_heartbeat_with_real_entries_stays_under_one_mib():
    """Worst case for each planned runner: 128-byte node ids, every capacity slot holding a 128-byte session id
    (a paid session's id is the caller's manifest id), serialised exactly as the gateway sends it."""
    from livepeer_gateway.http import _request_parts

    from livepeer_gateway.live_runner import LiveRunnerPriceInfo

    specs = [live_runner_apps.LiveRunnerApp(app=fal_app.APP_PREFIX + n, runner_url="http://fal-app:8990",
                                            price_info=LiveRunnerPriceInfo(m.get("price") or 0, "usd", "fixed"),
                                            capacity=fal_app.effective_capacity(n, m, 4, {}))
             for n, m in _catalog(1024).items()]
    for batch in live_runner_apps.plan_runner_batches(specs, max_apps_per_runner=1024):
        reg = live_runner_apps.LiveRunnerAppsRegistration(orchestrator_url=ORCH, secret=SECRET, apps=batch)
        reg.runner_id = "app-" + "r" * 124
        for i, handle in enumerate(reg.apps.values()):
            handle.app_id = f"app-{i:0124d}"
            handle._active_sessions = {f"{i:08d}-{s}-" + "s" * 117: "t" for s in range(max(handle.spec.capacity, 1))}
        _, _, body = _request_parts(ORCH, payload=reg._payload())
        assert len(body) <= live_runner_apps.DEFAULT_MAX_HEARTBEAT_BYTES < NODE_MAX_CONTROL_BODY


# --- startup, shutdown, restart ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_startup_registers_every_app_in_few_runners_and_routes_sessions(tmp_path):
    node = FakeNode()
    catalog = _catalog(860)
    with node.patch():
        app = fal_app.create_app(_args(tmp_path), catalog)
        await _start(app)
        assert node.app_count == 860 and len(node.runners) == 2
        assert max(node.bodies) < NODE_MAX_CONTROL_BODY
        # A reserve event names the node's app id; it reaches the job of that model.
        name = list(catalog)[700]
        app_id, runner = next((i, r) for r in node.runners.values() for i, e in r["apps"].items()
                              if e["app"] == fal_app.APP_PREFIX + name)
        sessions = app[fal_app.SESSIONS_KEY]
        group = app[fal_app.REGISTRATION_KEY].group
        group_runner = next(r for r in group.runners if r.runner_id == runner["id"])
        await group_runner._handle_o2r_message({"event": "reserved", "app_id": app_id, "session": "s1",
                                                "session_token": "tok"})
        job = sessions.jobs["s1"]
        assert job.name == fal_app.APP_PREFIX + name and job.route_id() == app_id
        await _cleanup(app)
    assert node.runners == {} and len(node.unregistered) == 2
    assert json.loads((tmp_path / "runners.json").read_text())["runners"] == []


@pytest.mark.asyncio
async def test_graceful_restart_registers_everything_at_once(tmp_path):
    node = FakeNode()
    with node.patch():
        first = fal_app.create_app(_args(tmp_path), _catalog(860))
        await _start(first)
        await _cleanup(first)  # SIGTERM: aiohttp runs shutdown and cleanup
        second = fal_app.create_app(_args(tmp_path), _catalog(860))
        await _start(second)
        assert node.app_count == 860
        await _cleanup(second)


@pytest.mark.asyncio
async def test_crash_restart_reclaims_the_old_runners_and_registers_everything_at_once(tmp_path, caplog):
    node = FakeNode()
    with node.patch():
        first = fal_app.create_app(_args(tmp_path), _catalog(860))
        await _start(first)
        old = set(node.runners)
        await _crash(first)
        assert node.app_count == 860  # the old apps still count against the node's 1,024-app limit
        second = fal_app.create_app(_args(tmp_path), _catalog(860))
        with caplog.at_level(logging.WARNING, logger="fal-app"):
            await _start(second)
        assert node.app_count == 860 and old.isdisjoint(node.runners)
        assert set(node.unregistered) == old
        assert "refused" not in caplog.text
        await _cleanup(second)


@pytest.mark.asyncio
async def test_crash_restart_without_a_state_file_is_refused_then_retried(tmp_path, caplog):
    """The window the state file closes: old apps count until the TTL; the refused runners are retried."""
    node = FakeNode()
    args = _args(tmp_path)
    args.state_file = ""
    with node.patch():
        first = fal_app.create_app(args, _catalog(860))
        await _start(first)
        await _crash(first)
        second = fal_app.create_app(args, _catalog(860))
        with caplog.at_level(logging.WARNING, logger="fal-app"), \
                mock.patch.object(fal_app, "retry_pending_apps", mock.AsyncMock()) as retry:
            await _start(second)
        assert "860 apps were refused by the orchestrator (app capacity reached)" in caplog.text
        group = retry.call_args.args[0]
        node.runners.clear()  # the TTL expires
        slept = []

        async def sleep(s):
            slept.append(s)

        await fal_app.retry_pending_apps(group, sleep=sleep)
        assert node.app_count == 860 and slept == [fal_app.RETRY_DELAY_S]
        await _cleanup(second)


@pytest.mark.asyncio
async def test_an_old_node_gets_one_runner_per_app_most_important_first(tmp_path, caplog):
    node = FakeNode(legacy=True)
    catalog = _catalog(300)
    registered = []

    async def register_runner(*a, app, **kw):
        registered.append(app)
        return SimpleNamespace(runner_id=app, close=mock.AsyncMock())

    def group(specs):
        return live_runner_apps.LiveRunnerAppGroup(orchestrator_url=ORCH, secret=SECRET, apps=specs)

    with node.patch(), caplog.at_level(logging.ERROR, logger="fal-app"):
        app = fal_app.create_app(_args(tmp_path), catalog, register_runner=register_runner, app_group=group)
        await _start(app)
    order = fal_app.registration_order(catalog)
    assert sorted(registered) == sorted(fal_app.APP_PREFIX + n for n in order[:fal_app.LEGACY_MAX_RUNNERS])
    assert "does not take multi-app runners" in caplog.text
    assert f"NOT registered: {300 - fal_app.LEGACY_MAX_RUNNERS}" in caplog.text
    await _cleanup(app)


@pytest.mark.asyncio
async def test_a_smaller_per_runner_limit_splits_the_runner(tmp_path):
    node = FakeNode(max_apps_per_runner=300)  # a node that takes fewer apps per runner than requested
    with node.patch():
        app = fal_app.create_app(_args(tmp_path), _catalog(860))
        await _start(app)
        assert node.app_count == 860
        assert all(len(r["apps"]) <= 300 for r in node.runners.values())
        await _cleanup(app)


@pytest.mark.asyncio
async def test_an_old_node_fallback_releases_the_group_and_its_state_file(tmp_path):
    import fcntl
    import os

    node = FakeNode(legacy=True)

    async def register_runner(*a, app, **kw):
        return SimpleNamespace(runner_id=app, close=mock.AsyncMock())

    def group(specs):
        return live_runner_apps.LiveRunnerAppGroup(orchestrator_url=ORCH, secret=SECRET, apps=specs,
                                                   state_path=tmp_path / "runners.json")

    with node.patch():
        app = fal_app.create_app(_args(tmp_path), _catalog(5), register_runner=register_runner, app_group=group)
        await _start(app)
    assert app[fal_app.REGISTRATION_KEY].group is None
    # The abandoned group no longer holds the state file: a later process can take it.
    fd = os.open(tmp_path / "runners.json.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    await _cleanup(app)
