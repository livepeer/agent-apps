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
    refused (size_unknown); the per-model apps keep their bound under FAL_PRICE_GUARD=refuse."""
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
    # The same job on bria's own top app, with the price guard on, is admitted by its bound, as before.
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    top = max(sv.variants_of(BRIA, MODELS[BRIA]), key=lambda v: v["price"])
    meta = fal_app.with_variants({BRIA: MODELS[BRIA]})[top["name"]]
    assert fal_app.size_check(meta, {"model_id": MODELS[BRIA]["model_id"], "video_url": "u"}) is None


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
