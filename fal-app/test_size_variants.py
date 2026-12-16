"""Size pricing in the runner (LPA-819 phase 2): with_variants, the size check and the FAL_SIZE_VARIANTS flag.

The cost function and the size blocks are tested in prices/ (LPA-850): prices/size_variants.py is the one copy,
copied into this image and built into sdk-service from the same agent-apps release.

Run:  python -m pytest fal-app/test_size_variants.py -q
"""
import asyncio
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from test_fal_app import fal_app

import size_variants as sv  # prices/size_variants.py, on the path through conftest.py

HERE = pathlib.Path(__file__).resolve().parent
PRICES = HERE.parent / "prices"
MODELS = json.loads((HERE / "models.json").read_text())["models"]
SIZED = {cap: e for cap, e in MODELS.items() if "size" in e}
# What a host registers: a retired cap is written at capacity 0 and skipped by _load_models (LPA-855).
ACTIVE = {cap: e for cap, e in MODELS.items() if e.get("capacity") != 0}


# --- registration and the size check ---------------------------------------------------------------------------


def test_a_base_app_never_fails_a_job_because_of_its_size_log(monkeypatch, caplog):
    meta = fal_app.with_variants(MODELS)["kling-o3-t2v"]
    with caplog.at_level("WARNING", logger="fal-app"):
        assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": 10**400}) is None
        assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": "15"}) is None
    assert sum("size over base" in r.getMessage() for r in caplog.records) == 2

    def boom(*_a, **_k):
        raise RuntimeError("sizing bug")

    monkeypatch.setattr(sv, "request_cost", boom)
    assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": "5"}) is None


def test_a_base_app_within_its_price_logs_no_warning(caplog):
    meta = fal_app.with_variants(MODELS)["kling-o3-t2v"]
    with caplog.at_level("INFO", logger="fal-app"):
        assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": "3"}) is None
    assert not [r for r in caplog.records if "size over base" in r.getMessage()]
    assert [r for r in caplog.records if r.getMessage().startswith("size base=")]


def test_with_variants_adds_one_entry_per_variant_at_its_price():
    out = fal_app.with_variants(MODELS)
    v = sv.variants_of("kling-o3-t2v", MODELS["kling-o3-t2v"])[0]
    meta = out[v["name"]]
    assert meta["model_id"] == MODELS["kling-o3-t2v"]["model_id"]
    assert meta["price"] == v["price"] and meta["variant_of"] == "kling-o3-t2v" and meta["sized"]
    assert out["kling-o3-t2v"]["price"] == MODELS["kling-o3-t2v"]["price"] and out["kling-o3-t2v"]["sized"]
    assert len(out) == len(MODELS) + sum(len(e["size"].get("variants") or []) for e in SIZED.values())


def test_a_sized_entry_sends_fals_defaults_and_an_unsized_one_does_not():
    out = fal_app.with_variants(MODELS)
    payload = {"model_id": MODELS["seedance-25-i2v"]["model_id"], "prompt": "p", "duration": "5"}
    sent = fal_app.build_input(payload, out["seedance-25-i2v"])
    assert sent["resolution"] == "720p"  # fal's schema default, priced at the 720p rate
    assert "resolution" not in fal_app.build_input(payload, MODELS["seedance-25-i2v"])  # flag off: unchanged
    caller = fal_app.build_input({**payload, "resolution": "480p"}, out["seedance-25-i2v"])
    assert caller["resolution"] == "480p"  # the caller's value always wins


def test_a_malformed_size_block_keeps_the_base_and_adds_no_variant():
    out = fal_app.with_variants({"m": {"model_id": "fal-ai/m", "price": 0.1, "size": {"variants": [{"max": 5}]}}})
    assert [k for k in out] == ["m"] and not any("variant_of" in v for v in out.values())


def test_the_cost_is_checked_on_the_arguments_fal_will_receive():
    """A catalog default or fixed argument applies before the check: omitting duration cannot pass as the rule's
    default when the catalog would send a longer one."""
    size = {"rule": {"kind": "duration", "param": "duration", "default": "5"}, "cost": {"unit_usd": 0.1},
            "defaults": {"duration": "5"}, "max": 10, "base_max": 1,
            "variants": [{"label": "5s", "price": 0.5}, {"label": "10s", "price": 1.0}]}
    base = {"model_id": "fal-ai/m", "price": 0.1, "default_args": {"duration": "10"}, "size": size}
    catalog = fal_app.with_variants({"m": base})
    refusal = fal_app.size_refusal(catalog["m--5s"], {"model_id": "fal-ai/m", "prompt": "p"})
    assert refusal and refusal["quantity"] == 10 and refusal["cost"] == pytest.approx(1.0)
    assert fal_app.size_refusal(catalog["m--10s"], {"model_id": "fal-ai/m", "prompt": "p"}) is None
    fixed = fal_app.with_variants({"m": {**base, "default_args": {}, "extra_args": {"duration": "10"}}})
    assert fal_app.size_refusal(fixed["m--5s"], {"model_id": "fal-ai/m", "duration": "5"})["quantity"] == 10


def test_a_variant_runs_a_job_whose_input_length_only_the_sdk_can_measure():
    size = {"rule": {"kind": "input", "inputs": ["audio_url"], "input_unit": "seconds"}, "cost": {"unit_usd": 0.1},
            "defaults": {}, "max": 60, "base_max": 1, "variants": [{"label": "16s", "price": 1.6}]}
    catalog = fal_app.with_variants({"m": {"model_id": "fal-ai/m", "price": 0.1, "size": size}})
    assert fal_app.size_refusal(catalog["m--16s"], {"model_id": "fal-ai/m", "audio_url": "https://x/a.mp3"}) is None


def test_a_variant_refuses_an_unpriced_tier():
    meta = fal_app.with_variants(MODELS)
    name = sv.variants_of("veo-t2v", MODELS["veo-t2v"])[-1]["name"]
    refusal = fal_app.size_refusal(meta[name], {"model_id": "m", "duration": "8s", "resolution": "8k"})
    assert refusal and refusal["reason"] == sv.UNPRICED


def test_the_top_variant_runs_a_job_of_unknown_size_or_above_every_price(caplog):
    """No job that runs today is refused (owner, 2026-12-11): sdk-service sends a job of unknown size (seedance
    `auto`) or one above every app to the model's top variant, which runs it, logged `size over top`."""
    meta = fal_app.with_variants(MODELS)
    top = sv.variants_of("seedance-25-i2v", MODELS["seedance-25-i2v"])[-1]["name"]
    lower = sv.variants_of("seedance-25-i2v", MODELS["seedance-25-i2v"])[0]["name"]
    assert meta[top]["variant_top"] and not meta[lower]["variant_top"]
    with caplog.at_level("WARNING", logger="fal-app"):
        assert fal_app.size_refusal(meta[top], {"model_id": "m", "duration": "auto"}) is None
        assert fal_app.size_refusal(meta[top], {"model_id": "m", "duration": "30", "resolution": "720p"}) is None
    assert sum("size over top" in r.getMessage() for r in caplog.records) == 2
    assert fal_app.size_refusal(meta[lower], {"model_id": "m", "duration": "auto"})["code"] == "size_above_variant"
    assert fal_app.size_refusal(meta[top], {"model_id": "m", "duration": "5", "resolution": "1080p"})


@pytest.mark.parametrize("cap", ["kling-45-t2v", "happywan-t2v"])
def test_a_strict_models_top_variant_refuses_what_it_does_not_cover(cap, caplog):
    """Owner decision B on #17 (2026-12-16): a STRICT model (size.strict) never runs a job above its top app on
    it (that would under pay the host). Its top variant refuses a job above the max or of unknown size before
    anything reaches fal, and still runs every job it covers, the Agent's largest (15 s at 1080p) included."""
    meta = fal_app.with_variants(MODELS)
    top = sv.variants_of(cap, MODELS[cap])[-1]["name"]
    assert meta[top]["variant_top"] and meta[top]["size"]["strict"] is True
    assert fal_app.size_refusal(meta[top], {"model_id": "m", "duration": 15, "resolution": "1080p"}) is None
    with caplog.at_level("WARNING", logger="fal-app"):
        above = fal_app.size_refusal(meta[top], {"model_id": "m", "duration": 16, "resolution": "1080p"})
        unknown = fal_app.size_refusal(meta[top], {"model_id": "m", "duration": "soon", "resolution": "1080p"})
    assert above["code"] == "size_above_variant" and above["reason"] == sv.ABOVE_MAX
    assert unknown["code"] == "size_above_variant" and unknown["reason"] == sv.UNKNOWN
    assert sum("size refuse strict" in r.getMessage() for r in caplog.records) == 2
    assert not [r for r in caplog.records if "size over top" in r.getMessage()]


def test_a_strict_sum_models_top_variant_still_runs_an_unmeasured_source():
    """fal-app cannot measure the source video (sdk-service measured it and routed by it): an unmeasured HappyWan edit
    runs on the top variant; one above 21 billed s at 1080p is refused by sdk-service, which measures it."""
    meta = fal_app.with_variants(MODELS)
    top = sv.variants_of("happywan-edit", MODELS["happywan-edit"])[-1]["name"]
    assert meta[top]["price"] == pytest.approx(4.2)
    assert fal_app.size_refusal(meta[top], {"model_id": "m", "prompt": "p", "source_url": "https://x/v.mp4"}) is None


def test_a_non_strict_top_variant_is_unchanged():
    meta = fal_app.with_variants(MODELS)
    top = sv.variants_of("seedance-25-i2v", MODELS["seedance-25-i2v"])[-1]["name"]
    assert "strict" not in meta[top]["size"]
    assert fal_app.size_refusal(meta[top], {"model_id": "m", "duration": "30", "resolution": "720p"}) is None


def test_an_exception_model_keeps_its_base_app_only_and_never_refuses():
    meta = fal_app.with_variants(MODELS)
    for cap in ("nemotron-omni-audio", "gemini-text", "wizper"):
        assert meta[cap] == MODELS[cap] and not meta[cap].get("sized"), cap
        assert not [n for n in meta if n.startswith(f"{cap}--")], cap
        assert fal_app.size_refusal(meta[cap], {"model_id": "m", "prompt": "p"}) is None


def test_a_phase1_app_name_runs_every_job_mains_phase1_check_accepts(caplog):
    """Old sdk-service + new fal-app: the old router sends a job to a phase-1 app name when main's check accepts
    it. The new fal-app runs every such job (logged `size under price` when it costs more), so nothing is refused
    after payment."""
    import phase1_payloads
    import size_phase1

    meta = fal_app.with_variants(MODELS)
    checked = accepted = under = 0
    with caplog.at_level("WARNING", logger="fal-app"):
        for cap, e in SIZED.items():
            size = e["size"]
            if "phase1_rule" not in size:
                continue
            tier = (size.get("cost") or {}).get("tier") or {}
            for v in sv.variants_of(cap, e):
                if "phase1_max" not in v:
                    continue
                for payload in phase1_payloads.payloads(size, list(tier.get("rates") or {})):
                    args = fal_app.build_input(payload, {**e, "sized": False})
                    checked += 1
                    if not size_phase1.check({"rule": size["phase1_rule"]}, {"max": v["phase1_max"]}, args)[0]:
                        continue
                    accepted += 1
                    assert fal_app.size_refusal(meta[v["name"]], payload) is None, (v["name"], payload)
        under = sum("size under price" in r.getMessage() for r in caplog.records)
    assert checked > 400 and accepted > 200, (checked, accepted)
    assert under > 0  # e.g. seedance `auto` (phase 1: 30 s) or a default that raises the cost


def test_a_phase1_app_name_still_refuses_what_main_refused_and_its_price_does_not_cover():
    meta = fal_app.with_variants(MODELS)
    refusal = fal_app.size_refusal(meta["kling-o3-i2v--5s"], {"model_id": "m", "prompt": "p", "duration": "8"})
    assert refusal and refusal["code"] == "size_above_variant"


def test_billed_units_reads_usage_and_the_billable_units_header():
    assert fal_app.billed_units({"usage": {"input_tokens": 3, "output_tokens": 4}}) == {
        "usage": {"input_tokens": 3, "output_tokens": 4}}
    exc = RuntimeError("x")
    exc.response_headers = {"X-Fal-Billable-Units": "5"}
    assert fal_app.billed_units(exc=exc) == {"billable_units": "5"}
    assert fal_app.billed_units({"video": {"url": "u"}}) == {}


def test_every_job_logs_one_fal_billed_line(caplog):
    job = SimpleNamespace(handle=SimpleNamespace(request_id="req1"), session_id="s1")
    with caplog.at_level("INFO", logger="fal-app"):
        fal_app.log_billed("fal-ai/m", job, result={"video": {"url": "u"}})
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("fal billed")]
    assert line == ["fal billed model=fal-ai/m request_id=req1 session=s1 outcome=ok billed=unreported"]


def test_variants_are_off_unless_the_flag_is_set(monkeypatch):
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    assert not fal_app.size_variants_enabled()
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    assert fal_app.size_variants_enabled()


@pytest.mark.parametrize("raw", ["", "0", "false", "off"])
def test_selection_off(monkeypatch, raw):
    monkeypatch.setenv("FAL_SIZE_VARIANTS", raw)
    assert fal_app.size_variant_selection() is None and not fal_app.size_variants_enabled()


@pytest.mark.parametrize("raw", ["1", "true", "yes", "all", " ALL "])
def test_selection_all(monkeypatch, raw):
    monkeypatch.setenv("FAL_SIZE_VARIANTS", raw)
    assert fal_app.size_variant_selection() is True
    assert set(fal_app.with_variants(MODELS, fal_app.size_variant_selection())) == set(fal_app.with_variants(MODELS))


def test_selection_list_registers_only_listed_models(monkeypatch):
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "kling-o3-t2v, ")
    sel = fal_app.size_variant_selection()
    assert sel == {"kling-o3-t2v"} and fal_app.size_variants_enabled()
    out = fal_app.with_variants(MODELS, sel)
    assert {m["variant_of"] for m in out.values() if "variant_of" in m} == {"kling-o3-t2v"}
    assert set(MODELS) <= set(out)


def test_selection_unknown_name_is_warned_and_ignored(caplog):
    with caplog.at_level("WARNING", logger="fal-app"):
        out = fal_app.with_variants(MODELS, {"kling-o3-t2v", "no-such-model"})
    assert {m["variant_of"] for m in out.values() if "variant_of" in m} == {"kling-o3-t2v"}
    assert [r for r in caplog.records if "no-such-model" in r.getMessage()]


class Provider:
    def __init__(self):
        self.calls = 0

    async def submit(self, *a, **k):
        self.calls += 1
        raise RuntimeError("provider not reachable in this test")


async def _client(catalog, name, register_runner=None):
    """A runner app for `catalog` with one session `s` reserved on the app `name`."""
    reg = SimpleNamespace(runner_id="r", stop_session=AsyncMock(), close=AsyncMock())
    registered = {}

    async def register(*args, app, **kwargs):
        registered[app] = kwargs["price"]
        if app == fal_app.APP_PREFIX + name:
            reg.reserve = kwargs["on_session_reserve"]
            return reg
        return SimpleNamespace(runner_id="other", close=AsyncMock())

    args = SimpleNamespace(orchestrator="unused", orchSecret="unused", runner_url="unused", price=0, capacity=1)
    app = fal_app.create_app(args, catalog, lease_s=5, register_runner=register)
    client = TestClient(TestServer(app), headers={"Livepeer-Session-Id": "s", "Livepeer-Runner-Route": "r"})
    await client.start_server()
    reg.reserve(SimpleNamespace(session_id="s"))
    return client, registered


VARIANT = sv.variant_name("kling-o3-i2v", "8s")
MODEL_ID = MODELS["kling-o3-i2v"]["model_id"]


@pytest_asyncio.fixture
async def runner(monkeypatch):
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    catalog = fal_app.with_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    client, registered = await _client(catalog, VARIANT)
    try:
        yield provider, client, registered
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_each_variant_registers_at_its_own_price(runner):
    _, _, registered = runner
    price = next(v["price"] for v in sv.variants_of("kling-o3-i2v", MODELS["kling-o3-i2v"]) if v["name"] == VARIANT)
    assert registered[fal_app.APP_PREFIX + VARIANT] == price
    assert registered[fal_app.APP_PREFIX + "kling-o3-i2v"] == MODELS["kling-o3-i2v"]["price"]


@pytest.mark.asyncio
async def test_the_runner_refuses_a_request_above_its_variant_before_calling_fal(runner):
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "10"})
    assert resp.status == 413
    body = await resp.json()
    assert body["code"] == "size_above_variant" and body["quantity"] == 10 and body["cost"] > body["price"]
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_the_runner_refuses_an_unknown_size(runner):
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "long"})
    assert resp.status == 413 and provider.calls == 0


@pytest.mark.asyncio
async def test_the_runner_accepts_a_request_within_its_variant(runner):
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "8"})
    assert resp.status == 202
    await asyncio.sleep(0.05)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_the_size_check_uses_the_overridden_price_that_is_advertised_and_paid(monkeypatch):
    """LR_PRICE_OVERRIDE: the variant is paid the override, so a job the override covers runs (no fleet stack sets
    an override; Copilot review on #15)."""
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    catalog = fal_app.with_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    name = sv.variant_name("kling-o3-i2v", "6s")
    reg = SimpleNamespace(runner_id="r", stop_session=AsyncMock(), close=AsyncMock())
    registered = {}

    async def register(*args, app, **kwargs):
        registered[app] = kwargs["price"]
        if app == fal_app.APP_PREFIX + name:
            reg.reserve = kwargs["on_session_reserve"]
            return reg
        return SimpleNamespace(runner_id="other", close=AsyncMock())

    args = SimpleNamespace(orchestrator="unused", orchSecret="unused", runner_url="unused", price=0, capacity=1)
    app = fal_app.create_app(args, catalog, 5.0, lease_s=5, register_runner=register)
    client = TestClient(TestServer(app), headers={"Livepeer-Session-Id": "s", "Livepeer-Runner-Route": "r"})
    await client.start_server()
    try:
        reg.reserve(SimpleNamespace(session_id="s"))
        assert registered[fal_app.APP_PREFIX + name] == 5.0
        # 8 s costs $0.896: above the 6 s variant's catalog price ($0.672), within the $5 override.
        resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "8"})
        assert resp.status == 202
        await asyncio.sleep(0.05)
        assert provider.calls == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_with_the_flag_off_a_base_app_runs_what_main_ran(monkeypatch):
    """Flag off (a fleet host whose stack lists no sizeVariants): no size check and no size log, so even a request
    the sizing cannot read is accepted as before."""
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    called = []
    monkeypatch.setattr(fal_app, "size_refusal", lambda *a: called.append(a))
    client, _ = await _client({"kling-o3-t2v": MODELS["kling-o3-t2v"]}, "kling-o3-t2v")
    try:
        resp = await client.post("/generate", json={"model_id": MODELS["kling-o3-t2v"]["model_id"],
                                                    "prompt": "p", "duration": 10**400})
        assert resp.status == 202 and called == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_control_center_variant_is_checked_without_the_flag(monkeypatch):
    """A Control Center runtime host lists every variant in fal.toml (runtime-app/entry.py applies
    managed_variants), so its variant apps refuse a request above their max (main's check) even though
    FAL_SIZE_VARIANTS is not set."""
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    catalog = fal_app.managed_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    client, _ = await _client(catalog, VARIANT)
    try:
        resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "10"})
        assert resp.status == 413 and provider.calls == 0
    finally:
        await client.close()


def _legacy_catalog():
    """kling-o3-i2v as agent-apps main's own catalog format (--models / LR_MODELS_FILE): a rule and variants with
    `max`, no phase-2 cost block and no phase1_max."""
    entry = dict(MODELS["kling-o3-i2v"])
    entry["size"] = {"base_max": 3.0, "rule": {"kind": "duration", "param": "duration", "default": "5"},
                     "variants": [{"label": "5s", "price": 0.56, "max": 5.0}, {"label": "8s", "price": 0.896, "max": 8.0}]}
    return {"kling-o3-i2v": entry}


def test_a_main_format_catalog_keeps_each_variants_limit_without_the_flag():
    catalog = fal_app.managed_variants(_legacy_catalog())
    five, eight = catalog[sv.variant_name("kling-o3-i2v", "5s")], catalog[sv.variant_name("kling-o3-i2v", "8s")]
    assert five["variant"]["phase1_max"] == 5.0 and eight["variant"]["phase1_max"] == 8.0
    assert five["size"]["phase1_rule"] == {"kind": "duration", "param": "duration", "default": "5"}
    assert fal_app.managed_size_refusal(five, {"prompt": "p", "duration": "5"}) is None
    refused = fal_app.managed_size_refusal(five, {"prompt": "p", "duration": "8"})
    assert refused["code"] == "size_above_variant" and "above this variant's 5" in refused["error"]
    assert fal_app.managed_size_refusal(eight, {"prompt": "p", "duration": "8"}) is None


def test_main_registers_variants_only_with_the_flag(monkeypatch):
    """The standalone image: FAL_SIZE_VARIANTS selects simple-infra's phase-2 variants; unset, it serves what
    agent-apps main served (managed_variants, as runtime-app/entry.py)."""
    seen = {}
    monkeypatch.setattr(fal_app, "_parse_args", lambda: SimpleNamespace(models=None, host="h"))
    monkeypatch.setattr(fal_app, "create_app", lambda args, catalog, override=None: seen.setdefault("n", len(catalog)))
    monkeypatch.setattr(fal_app.web, "run_app", lambda *a, **k: None)
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    fal_app.main()
    assert seen.pop("n") == len(fal_app.managed_variants(ACTIVE))
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "all")
    fal_app.main()
    assert seen.pop("n") == len(fal_app.with_variants(ACTIVE))


# --- the image and the app limits -------------------------------------------------------------------------------

NODE_MAX_RUNNERS = 256  # livepeer/node orchestrator/registry.go `maxRunners`: runners one orchestrator registers


def test_dockerfile_copies_the_sizing_module():
    df = (HERE / "Dockerfile").read_text()
    assert "prices/size_variants.py" in df and "prices/size_phase1.py" in df
    # The build context is an allowlist: a file it does not name is not there to copy.
    allowed = (HERE.parent / ".dockerignore").read_text().splitlines()
    assert "!prices/size_variants.py" in allowed and "!prices/size_phase1.py" in allowed
    assert "fal-app/lcc-main-sizes.json" in df and "!fal-app/lcc-main-sizes.json" in allowed


def test_the_runtime_context_carries_the_sizing_module():
    prepare = (HERE.parent / "runtime-app" / "prepare.py").read_text()
    assert '"size_variants.py"' in prepare and '"size_phase1.py"' in prepare
    assert '"lcc-main-sizes.json"' in prepare


def test_a_fal_host_registers_at_most_250_apps():
    """One runner per app; livepeer/node keeps at most 256 per orchestrator, so the rest are silently dropped.
    The base apps plus every rung stay at or under 250, 6 under the limit (owner, 2026-12-11). A Control Center
    runtime host (fal.toml) lists the same apps less the zero-capacity and unpriced ones."""
    import build_rates as br

    assert br.MAX_APPS_PER_HOST == 250 and br.MAX_APPS_PER_HOST <= NODE_MAX_RUNNERS - 6
    everything = fal_app.with_variants(fal_app._load_models(str(HERE / "models.json")), True)
    assert len(everything) <= br.MAX_APPS_PER_HOST
    assert len(everything) == len(ACTIVE) + sum(
        len(e["size"].get("variants") or []) for c, e in SIZED.items() if c in ACTIVE and not e["size"].get("exception"))
