"""The shared price-step apps on fal-app (LPA-819 design d2, owner 2026-12-17).

storyboard/falpay-c<cents>: one fixed price each, open to every offered model the catalog's "shared" block lists. The
job names its model in the payload's `capability` field; the runner refuses, before fal is called, a model it does not
offer, a job the shared app's price does not cover, and a job whose size it cannot work out (an unmeasured input
included). Each model's capacity holds across all of its apps, the shared ones included.

Run:  python -m pytest fal-app/test_shared_apps.py -q
"""
import asyncio
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from fake_node import BOOTSTRAP, FakeNode
from test_fal_app import fal_app

import size_variants as sv  # prices/size_variants.py, on the path through conftest.py

HERE = pathlib.Path(__file__).resolve().parent
DOC = json.loads((HERE / "models.json").read_text())
MODELS = DOC["models"]
SHARED = fal_app.load_shared(HERE / "models.json")
VEO = "veo-t2v"
VEO_8S = {"model_id": MODELS[VEO]["model_id"], "prompt": "p", "resolution": "720p", "duration": 8}  # $1.20 at fal
BRIA = "bria-video-bg-remove"


class Provider:
    """fal: records each call's arguments, then fails it (no network in these tests)."""

    def __init__(self, hold: asyncio.Event | None = None):
        self.calls, self.arguments, self.hold = 0, [], hold

    async def submit(self, model_id, *, arguments, **_):
        self.calls += 1
        self.arguments.append((model_id, arguments))
        if self.hold is not None:
            await self.hold.wait()
        raise RuntimeError("provider not reachable in this test")


def _catalog(*caps, capacity=None, fleet=True):
    models = {c: ({**MODELS[c], "capacity": capacity} if capacity else MODELS[c]) for c in caps}
    variants = (fal_app.with_variants if fleet else fal_app.managed_variants)(models)
    return fal_app.with_shared(variants, SHARED)


async def _client(catalog, sessions: dict):
    """A runner for `catalog`; `sessions` maps a session id to the app id it is reserved on (route id = session id)."""
    node = FakeNode(ids={app: sid for sid, app in sessions.items()})
    args = SimpleNamespace(orchestrator="http://unused", orchSecret=BOOTSTRAP, runner_url="unused", price=0, capacity=1)
    app = fal_app.create_app(args, catalog, lease_s=5, runner_options=node.options())
    client = TestClient(TestServer(app))
    await client.start_server()
    for sid, app_id in sessions.items():
        await node.reserve(app_id, sid)
    return client, node


def _post(client, sid, body):
    return client.post("/generate", json=body, headers={"Livepeer-Session-Id": sid, "Livepeer-Runner-Route": sid})


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)  # a shared app guards whatever the flag says
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    p = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", p.submit, raising=False)
    return p


# --- registration ---------------------------------------------------------------------------------------------------


def test_the_catalog_lists_29_shared_apps_open_to_every_offered_model():
    assert SHARED["capability_field"] == fal_app.SHARED_FIELD == "capability"
    assert len(SHARED["apps"]) == 29 and SHARED["apps"][0] == {"name": "falpay-c2", "price": 0.02}
    assert SHARED["apps"][-1] == {"name": "falpay-c1500", "price": 15.0}
    assert VEO in SHARED["models"] and "gemini-text" not in SHARED["models"]  # not offered: no shared app runs it


def test_with_shared_adds_the_apps_only_for_models_this_host_has():
    catalog = _catalog(VEO, BRIA)
    shared = {n: m for n, m in catalog.items() if m.get("shared_tier")}
    assert len(shared) == 29
    meta = shared["falpay-c121"]
    assert fal_app.app_id_for("falpay-c121", meta) == "storyboard/falpay-c121" and meta["price"] == 1.21
    assert set(meta["shared_models"]) == {VEO, BRIA}
    assert meta["capacity"] == max(MODELS[VEO]["capacity"], MODELS[BRIA]["capacity"])
    # A host whose catalog has none of the listed models (or no shared block) registers no shared app.
    assert not any(m.get("shared_tier") for m in fal_app.with_shared({"gemini-text": MODELS["gemini-text"]},
                                                                      SHARED).values())
    assert fal_app.with_shared({VEO: MODELS[VEO]}, {}) == {VEO: MODELS[VEO]}


@pytest.mark.asyncio
async def test_the_shared_apps_register_on_the_one_runner_at_their_prices(provider):
    client, node = await _client(_catalog(VEO), {"s": "storyboard/falpay-c121"})
    try:
        prices = node.prices()
        assert prices["storyboard/falpay-c2"] == 0.02 and prices["storyboard/falpay-c1500"] == 15.0
        assert prices[f"storyboard/fal-{VEO}"] == MODELS[VEO]["price"]
        assert len(node.runners) == 1 and len(prices) == 1 + len(MODELS[VEO]["size"]["variants"]) + 29
    finally:
        await client.close()


# --- the shared-app guard -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_job_its_shared_price_covers_runs_as_its_model_without_the_capability_field(provider):
    """veo-t2v 720p 8 s costs $1.20: admitted on the $1.21 shared app; fal gets veo's own arguments (and fal's
    defaults), not `capability`."""
    client, _ = await _client(_catalog(VEO), {"s": "storyboard/falpay-c121"})
    try:
        resp = await _post(client, "s", {**VEO_8S, "capability": VEO})
        assert resp.status == 202, await resp.text()
        await asyncio.sleep(0.05)
        assert provider.calls == 1
        model_id, arguments = provider.arguments[0]
        assert model_id == MODELS[VEO]["model_id"] and "capability" not in arguments
        assert arguments["duration"] == 8 and arguments["resolution"] == "720p"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_job_above_the_shared_price_is_refused_before_fal(provider):
    client, _ = await _client(_catalog(VEO), {"s": "storyboard/falpay-c97"})
    try:
        resp = await _post(client, "s", {**VEO_8S, "capability": VEO})
        body = await resp.json()
        assert resp.status == 413 and body["code"] == "size_above_price"
        assert body["price"] == 0.97 and body["cost"] == pytest.approx(1.2)
        assert body["app"] == "storyboard/falpay-c97" and body["capability"] == VEO
        assert provider.calls == 0
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [None, "", "no-such-model", "gemini-text", "kling-o3-t2v"])
async def test_a_model_this_host_does_not_offer_is_refused_before_fal(provider, capability):
    """Missing, unknown, not offered by the release (gemini-text), or offered but not on this host (kling-o3-t2v is
    not in this catalog): refused, nothing reaches fal."""
    client, _ = await _client(_catalog(VEO), {"s": "storyboard/falpay-c121"})
    try:
        body = {**VEO_8S, **({"capability": capability} if capability is not None else {})}
        resp = await _post(client, "s", body)
        out = await resp.json()
        assert resp.status == 422 and out["code"] == "shared_refused", out
        assert provider.calls == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_model_id_that_is_not_the_capabilitys_endpoint_is_refused(provider):
    client, _ = await _client(_catalog(VEO, BRIA), {"s": "storyboard/falpay-c121"})
    try:
        resp = await _post(client, "s", {**VEO_8S, "capability": BRIA})
        assert resp.status == 400 and provider.calls == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_an_unknown_size_is_refused_on_a_shared_app_even_where_the_biggest_job_fits(provider, monkeypatch):
    """Owner D3: no bound. bria's biggest job (60 s, $3) fits the $15 app, but an input that cannot be measured is
    refused (size_unknown); under FAL_PRICE_GUARD=refuse the per-model apps refuse it too (review 2026-12-17)."""
    monkeypatch.setattr(fal_app, "probe_fetch_range", lambda *a, **k: (_ for _ in ()).throw(OSError("unreachable")))
    client, _ = await _client(_catalog(BRIA), {"s": "storyboard/falpay-c1500"})
    try:
        body = {"model_id": MODELS[BRIA]["model_id"], "video_url": "https://example.com/v.mp4", "capability": BRIA}
        resp = await _post(client, "s", body)
        out = await resp.json()
        assert resp.status == 413 and out["code"] == "size_unknown", out
        assert provider.calls == 0
    finally:
        await client.close()
    # The same job on bria's own top app, with the price guard on, is refused too: no bound is admitted.
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    top = max(sv.variants_of(BRIA, MODELS[BRIA]), key=lambda v: v["price"])
    meta = fal_app.with_variants({BRIA: MODELS[BRIA]})[top["name"]]
    assert fal_app.size_check(meta, {"model_id": MODELS[BRIA]["model_id"], "video_url": "u"})["code"] == "size_unknown"


def test_a_measured_input_is_priced_at_its_length_on_a_shared_app():
    """bria 73/24 s ($0.152) fits the $0.18 shared app and not the $0.15 one."""
    catalog = _catalog(BRIA)
    url = "https://example.com/v.mp4"
    payload = {"model_id": MODELS[BRIA]["model_id"], "video_url": url, "capability": BRIA}
    measured = {"video_url": (url, 73 / 24)}
    for name, ok in (("falpay-c18", True), ("falpay-c15", False)):
        meta, refusal = fal_app.shared_job_meta(catalog[name], payload)
        assert refusal is None
        assert (fal_app.size_check(meta, payload, measured) is None) == ok, name


# --- capacity across all of a model's apps ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_models_capacity_holds_across_its_own_and_shared_apps(monkeypatch):
    """veo-t2v at capacity 1: a job on its base app holds the model's one slot, so a job on a shared app is refused
    (503 model_at_capacity) until the first ends; then it is admitted."""
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    hold = asyncio.Event()
    provider = Provider(hold)
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    base = f"storyboard/fal-{VEO}--4k8s"
    client, _ = await _client(_catalog(VEO, capacity=1), {"a": base, "b": "storyboard/falpay-c121",
                                                          "c": "storyboard/falpay-c151"})
    try:
        assert (await _post(client, "a", {**VEO_8S})).status == 202
        await asyncio.sleep(0.05)
        resp = await _post(client, "b", {**VEO_8S, "capability": VEO})
        assert resp.status == 503 and (await resp.json())["code"] == "model_at_capacity"
        hold.set()  # the first job ends (fal fails it): its slot is free again
        await asyncio.sleep(0.05)
        resp = await _post(client, "c", {**VEO_8S, "capability": VEO})
        assert resp.status == 202, await resp.text()
        await asyncio.sleep(0.05)
        assert provider.calls == 2
    finally:
        hold.set()
        await client.close()


def test_model_slots_count_per_model_and_never_below_zero():
    slots = fal_app.ModelSlots({"m": 2})
    assert slots.acquire("m") and slots.acquire("m") and not slots.acquire("m")
    slots.release("m")
    assert slots.acquire("m")
    for _ in range(5):
        slots.release("m")
    assert slots.busy["m"] == 0
    assert slots.acquire("other") and slots.acquire(None)  # no limit known: not limited here


def test_capacity_limits_come_from_each_models_base_entry():
    catalog = _catalog(VEO, BRIA, capacity=3)
    assert fal_app.model_capacities(catalog) == {VEO: 3, BRIA: 3}
    assert fal_app.model_key(f"{VEO}--4k8s", catalog[f"{VEO}--4k8s"]) == VEO
    assert fal_app.model_key("falpay-c2", catalog["falpay-c2"]) is None


def test_an_lcc_host_guards_its_shared_apps_the_same_way(monkeypatch):
    """A Control Center host (managed_variants, FAL_SIZE_VARIANTS and FAL_PRICE_GUARD unset) lists the shared apps
    of its models.json too, and runs the same guard on them: fal's defaults are sent and a job above the price is
    refused."""
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    catalog = _catalog(VEO, fleet=False)
    payload = {**VEO_8S, "capability": VEO}
    meta, refusal = fal_app.shared_job_meta(catalog["falpay-c121"], payload)
    assert refusal is None and meta["sized"] and "main_size" not in meta and "managed_variant" not in meta
    assert fal_app.size_check(meta, payload) is None
    meta, _ = fal_app.shared_job_meta(catalog["falpay-c97"], payload)
    assert fal_app.size_check(meta, payload)["code"] == "size_above_price"


# --- review 2026-12-17 ----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_price_override_is_the_price_a_shared_app_checks_against(provider, monkeypatch):
    """LR_PRICE_OVERRIDE advertises one price for every app: a shared app's job is checked against that price (the
    registration's), not its tier's. veo 720p 8 s ($1.20) on falpay-c121 at an override of $0.50 is refused."""
    node = FakeNode(ids={"storyboard/falpay-c121": "s"})
    args = SimpleNamespace(orchestrator="http://unused", orchSecret=BOOTSTRAP, runner_url="unused", price=0, capacity=1)
    app = fal_app.create_app(args, _catalog(VEO), 0.5, lease_s=5, runner_options=node.options())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await node.reserve("storyboard/falpay-c121", "s")
        assert node.prices()["storyboard/falpay-c121"] == 0.5
        resp = await _post(client, "s", {**VEO_8S, "capability": VEO})
        out = await resp.json()
        assert resp.status == 413 and out["code"] == "size_above_price" and out["price"] == 0.5, out
        assert provider.calls == 0
    finally:
        await client.close()
    meta, refusal = fal_app.shared_job_meta({**_catalog(VEO)["falpay-c121"], "price": 0.5}, {**VEO_8S, "capability": VEO})
    assert refusal is None and meta["price"] == 0.5


def test_capacity_overrides_apply_before_the_shared_apps_and_zero_turns_a_model_off():
    catalog = _catalog(VEO, BRIA)
    out = fal_app.with_capacities(catalog, 1, {VEO: 0, BRIA: 3})
    shared = out["falpay-c121"]
    assert set(shared["shared_models"]) == {BRIA} and shared["capacity"] == 3
    assert out[VEO]["capacity"] == 0 and out[BRIA]["capacity"] == 3
    assert all(m["capacity"] == 3 for n, m in out.items() if m.get("variant_of") == BRIA)
    none = fal_app.with_capacities(catalog, 1, {VEO: 0, BRIA: 0})["falpay-c121"]
    assert none["shared_models"] == {} and none["capacity"] == 0
    # the shared app then refuses the model the override turned off
    meta, refusal = fal_app.shared_job_meta(shared, {**VEO_8S, "capability": VEO})
    assert meta is None and refusal["code"] == "shared_refused"


def test_a_model_limit_of_zero_refuses_never_unlimited():
    slots = fal_app.ModelSlots({"m": 0, "n": 1})
    assert not slots.acquire("m")
    assert slots.acquire("n") and not slots.acquire("n")
    assert slots.acquire("other")  # a model with no limit here


@pytest.mark.asyncio
async def test_a_capacity_override_is_what_a_shared_app_advertises_and_enforces(provider, monkeypatch):
    monkeypatch.setenv("LR_CAPACITY_OVERRIDES", json.dumps({VEO: 0}))
    hold = asyncio.Event()
    client, node = await _client(_catalog(VEO, BRIA), {"s": "storyboard/falpay-c121"})
    try:
        caps = {e["app"]: e["capacity"] for r in node.runners.values() for e in r["apps"].values()}
        # node reads capacity 0 as 1 (registry.go validateApp): a model turned off is advertised "busy" instead, which
        # node does not admit, and stays registered
        assert node.entry(f"storyboard/fal-{VEO}")["status"] == "busy" and not node.admits(f"storyboard/fal-{VEO}")
        assert caps[f"storyboard/fal-{VEO}"] == 1
        assert caps["storyboard/falpay-c121"] == MODELS[BRIA]["capacity"]
        resp = await _post(client, "s", {**VEO_8S, "capability": VEO})
        assert resp.status == 422 and (await resp.json())["code"] == "shared_refused"
    finally:
        hold.set()
        await client.close()


def test_a_cancelled_job_keeps_its_model_slot_until_the_provider_cancel_resolves():
    async def run():
        slots = fal_app.ModelSlots({"m": 1})
        job = fal_app.FalJob("s", {}, slots, "m")
        assert job.admit({}, "m") and slots.busy["m"] == 1
        gate, cancelled = asyncio.Event(), []

        class Handle:
            request_id = "r"

            async def cancel(self):
                await gate.wait()
                cancelled.append(True)

        job.handle = Handle()
        job.submission = asyncio.get_running_loop().create_future()
        job.submission.set_result(job.handle)
        task = asyncio.create_task(job.cancel())
        await asyncio.sleep(0.01)
        assert slots.busy["m"] == 1 and not slots.acquire("m")  # still held while fal has not confirmed
        gate.set()
        await task
        assert cancelled and slots.busy["m"] == 0

        # a submission still in flight: the slot is released when the deferred cancel ends
        job = fal_app.FalJob("t", {}, slots, "m")
        assert job.admit({}, "m")
        submitted = asyncio.get_running_loop().create_future()
        job.submission = asyncio.ensure_future(submitted)
        pending = await job.cancel()
        assert pending is not None and slots.busy["m"] == 1
        submitted.set_result(Handle())
        await pending
        assert slots.busy["m"] == 0

        # a run that ends with the request still live at fal (a client timeout) leaves the slot to cancel()
        job = fal_app.FalJob("u", {}, slots, "m")
        assert job.admit({}, "m")
        job.handle = Handle()
        gate.clear()

        async def _run(payload, report):
            raise RuntimeError("client deadline")

        job._run = _run
        with pytest.raises(RuntimeError):
            await job.run({}, None)
        assert slots.busy["m"] == 1  # fal may still be rendering it
        gate.set()
        await job.cancel()
        assert slots.busy["m"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["log", "refuse"])
@pytest.mark.asyncio
async def test_an_unknown_app_route_is_rejected_after_one_lookup(provider, monkeypatch, mode):
    monkeypatch.setenv("FAL_PRICE_GUARD", mode)
    client, _ = await _client(_catalog(VEO), {})
    try:
        sessions = client.server.app[fal_app.SESSIONS_KEY]
        lookup = AsyncMock(wraps=sessions.lookup)
        monkeypatch.setattr(sessions, "lookup", lookup)
        resp = await client.post("/generate", json=VEO_8S, headers={"Livepeer-Session-Id": "unknown"})
        assert resp.status == 404
        lookup.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_first_keyed_shared_request_measures_in_log_mode(provider, monkeypatch):
    app_id = "storyboard/falpay-c18"
    client, node = await _client(_catalog(BRIA), {})
    sessions = client.server.app[fal_app.SESSIONS_KEY]
    lookup = AsyncMock(wraps=sessions.lookup)
    url = "https://media.example/clip.mp4"
    measure = AsyncMock(return_value={"video_url": (url, 2.0)})
    monkeypatch.setattr(sessions, "lookup", lookup)
    monkeypatch.setattr(fal_app, "guard_measure", measure)
    try:
        response = await client.post(
            "/generate", json={"model_id": MODELS[BRIA]["model_id"], "capability": BRIA, "video_url": url},
            headers={"App-Job-Id": "ab" * 32, "Livepeer-Runner-Route": node.listed()[app_id]},
        )
        assert response.status == 202, await response.text()
        lookup.assert_awaited_once()
        measure.assert_awaited_once()
        assert measure.await_args.args[0]["capability"] == BRIA
    finally:
        await client.close()


@pytest.mark.parametrize("cap,args", [
    ("cosmos-3-i2v", {"image_url": "https://x/i.png", "num_frames": 189}),
    ("wan-22-t2v-lora", {"prompt": "p", "num_frames": 81}),
    ("ltx-q-t2v", {"prompt": "p", "num_frames": 121}),
])
def test_the_guard_refuses_a_frame_rate_above_fals_largest_in_every_mode(cap, args, monkeypatch):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    meta = MODELS[cap]
    payload = {"model_id": meta["model_id"], **args}
    assert fal_app.guard_refusal(meta, {**payload, "frames_per_second": 60}) is None
    body = fal_app.guard_refusal(meta, {**payload, "frames_per_second": 61})
    assert body is not None and body["code"] == "guard_refused" and "frames_per_second" in body["reason"]


@pytest.mark.parametrize("cap", ["nano-banana-3", "nano-banana-3-edit"])
def test_nano_banana_pins_thinking_and_search_so_the_token_bound_holds(cap):
    meta = MODELS[cap]
    payload = {"model_id": meta["model_id"], "prompt": "p", "num_images": 1}
    if cap.endswith("edit"):
        payload["image_urls"] = ["https://x/a.png"]
    sent = fal_app.fal_input({**payload, "thinking_level": "high", "enable_web_search": True,
                              "enable_image_search": True}, meta)
    assert (sent["thinking_level"], sent["enable_web_search"], sent["enable_image_search"]) == ("minimal", False, False)
    # and the guard requires them, should a catalog ever drop the pins
    bare = {k: v for k, v in meta.items() if k != "extra_args"}
    for name, value in (("thinking_level", "high"), ("enable_web_search", True), ("enable_image_search", True)):
        body = fal_app.guard_refusal(bare, {**payload, name: value})
        assert body is not None and name in body["reason"], name
    assert fal_app.guard_refusal(meta, payload) is None


@pytest.mark.parametrize("before_end,admitted", [(2 * sv.OFFER_END_HORIZON_S, True), (sv.OFFER_END_HORIZON_S + 1, True),
                                                 (sv.OFFER_END_HORIZON_S, False), (60, False), (-1, False)])
def test_a_happywan_job_is_admitted_at_the_offer_rate_only_while_it_cannot_outlive_the_offer(
        provider, monkeypatch, before_end, admitted):
    """The runtime path, on the wall clock (the conftest's list-rate pin opted out): happywan-edit 480p with a
    6.08 s source is $0.304 at fal's 50% rate and $0.608 at the list rate. On the $0.33 shared app it runs while the
    job's whole life (OFFER_END_HORIZON_S) ends before the offer does, and is refused from then on, so a job billed
    after the end is never run below its cost."""
    import types

    end = sv._number(MODELS["happywan-edit"]["size"]["cost"]["offer"]["until_unix"])
    monkeypatch.setattr(sv, "CLOCK", None)
    monkeypatch.setattr(sv, "time", types.SimpleNamespace(time=lambda: end - before_end))
    cap = "happywan-edit"
    url = "https://storage.googleapis.com/b/src.mp4"
    meta, refusal = fal_app.shared_job_meta(_catalog(cap)["falpay-c33"], {"model_id": MODELS[cap]["model_id"],
                                                                         "capability": cap})
    assert refusal is None
    payload = {"model_id": MODELS[cap]["model_id"], "video_url": url, "resolution": "480p", "capability": cap}
    body = fal_app.size_check(meta, payload, {"video_url": (url, 6.08)})
    if admitted:
        assert body is None
    else:
        assert body["code"] == "size_above_price" and body["cost"] == pytest.approx(0.608), body


# --- node refuses what ModelSlots would refuse, before payment (prod 2026-12-19) ---------------------------------------
# Node v1.0.13 counts capacity per app (registry.go checkCapacity, before any payment); ModelSlots counts it per model
# across all of the model's apps. Each heartbeat therefore advertises the model's free slots (live_admission).

SEED = "seedance-26-ref2v"  # capacity 4: the model of the 2026-12-19 incident (5 sessions reserved and paid on a host)


def _seed_apps(node):
    """Every app whose jobs count against SEED: its base app, its size variants and the shared apps."""
    return sorted(e["app"] for r in node.runners.values() for e in r["apps"].values()
                  if e["app"].startswith(f"storyboard/fal-{SEED}") or e["app"].startswith("storyboard/falpay-"))


@pytest.mark.asyncio
async def test_a_full_model_is_advertised_busy_on_every_app_and_no_app_is_removed(provider):
    """4 Seedance jobs hold the model's 4 slots: the next heartbeat marks every one of its apps "busy", so node refuses
    a 5th reservation itself (unpaid); every app keeps its id and its sessions. A freed slot opens them again."""
    assert MODELS[SEED]["capacity"] == 4 and SEED in SHARED["models"]
    client, node = await _client(_catalog(SEED), {})
    runner, slots = client.app[fal_app.RUNNER_KEY], client.app[fal_app.SESSIONS_KEY].slots
    try:
        apps, listed = _seed_apps(node), node.listed()
        assert len(apps) > 2 and all(node.admits(a) for a in apps)
        assert all(node.entry(a)["capacity"] == 4 for a in apps)
        for _ in range(4):
            assert slots.acquire(SEED)
        await runner.heartbeat()
        assert all(node.entry(a)["status"] == "busy" and not node.admits(a) for a in apps)
        assert all(1 <= node.entry(a)["capacity"] <= 10000 for a in apps)  # never 0: node would read it as 1
        assert node.listed() == listed and not node.unregistered  # no app drained, removed or re-registered
        slots.release(SEED)
        await runner.heartbeat()
        assert all(node.entry(a)["status"] == "ready" and node.admits(a) for a in apps)
        assert node.listed() == listed
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_each_app_admits_its_own_sessions_plus_the_models_free_slots(provider):
    """Node admits on an app while its own sessions are below its capacity: an app with 2 sessions of a model with 1
    free slot is advertised at 3; an app with none at 1; never above the catalog capacity."""
    base = f"storyboard/fal-{SEED}"
    client, node = await _client(_catalog(SEED), {"a": base, "b": base})
    runner, slots = client.app[fal_app.RUNNER_KEY], client.app[fal_app.SESSIONS_KEY].slots
    try:
        for _ in range(3):  # a, b and one job on another app
            assert slots.acquire(SEED)
        await runner.heartbeat()  # node's answer carries each app's sessions
        await runner.heartbeat()
        other = next(a for a in _seed_apps(node) if a != base)
        assert node.entry(base)["capacity"] == 3 and node.entry(other)["capacity"] == 1
        assert node.admits(base) and node.admits(other)
        await node.reserve(other, "c")  # the free slot is taken on the other app: node refuses a 2nd there
        assert not node.admits(other)
        assert len(node.sessions[node.listed()[base]]) == 2
        slots.busy[SEED] = 0  # every job ended
        await runner.heartbeat()
        await runner.heartbeat()
        assert node.entry(base)["capacity"] == 4 and node.entry(other)["capacity"] == 4  # the catalog capacity
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_job_holding_the_last_slot_closes_every_app_of_its_model_on_the_next_heartbeat(monkeypatch):
    """End to end: a real job on veo's base app holds its one slot; the next heartbeat makes node refuse veo on every
    app (the shared ones too, which run only veo here) instead of selling a session the runner answers with 503."""
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    hold = asyncio.Event()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", Provider(hold).submit, raising=False)
    base = f"storyboard/fal-{VEO}--4k8s"
    client, node = await _client(_catalog(VEO, capacity=1), {"a": base})
    runner = client.app[fal_app.RUNNER_KEY]
    try:
        assert node.admits("storyboard/falpay-c121")
        assert (await _post(client, "a", {**VEO_8S})).status == 202
        await asyncio.sleep(0.05)
        await runner.heartbeat()
        assert not node.admits("storyboard/falpay-c121") and not node.admits(f"storyboard/fal-{VEO}")
        assert not node.admits(base)
        hold.set()  # the job ends: its slot is free again
        await asyncio.sleep(0.05)
        await runner.heartbeat()
        assert node.admits("storyboard/falpay-c121") and node.admits(f"storyboard/fal-{VEO}")
    finally:
        hold.set()
        await client.close()


def test_live_admission_leaves_models_without_a_limit_and_never_advertises_zero():
    slots = fal_app.ModelSlots({"m": 2, "off": 0})
    live = fal_app.live_admission(slots, {"a": ["m"], "s": ["m", "n"], "o": ["off"], "e": []},
                                  {"a": 2, "s": 2, "o": 0, "e": 0}, {"a": 1})
    assert live("unknown") == {} and live("s") == {}  # a model with no limit here: the static entry
    assert live("a") == {"status": "ready", "capacity": 2}
    assert live("o") == {"status": "busy", "capacity": 1} and live("e") == {"status": "busy", "capacity": 1}
    slots.acquire("m")
    assert live("a") == {"status": "ready", "capacity": 2}  # 1 session + 1 free
    slots.acquire("m")
    assert live("a") == {"status": "busy", "capacity": 1}
    assert slots.free("m") == 0 and slots.free("n") is None
