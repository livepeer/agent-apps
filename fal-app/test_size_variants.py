"""Size variants (LPA-819): the size blocks in models.json, the sizing rules and the runner's size check.

Run:  python -m pytest fal-app/test_size_variants.py -q
"""
import json
import pathlib
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from test_fal_app import fal_app

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import size_variants as sv

MODELS = json.loads((HERE / "models.json").read_text())["models"]
SIZED = {cap: e for cap, e in MODELS.items() if "size" in e}

# The signer refuses a fixed price above this (simple-infra agent-fleet/render/signer.py MAX_FIXED_PRICE).
MAX_FIXED_PRICE_USD = 5.0


# --- size blocks in models.json --------------------------------------------------------------------------------


def test_every_size_block_is_well_formed():
    assert SIZED, "models.json declares no size variants"
    for cap, e in SIZED.items():
        size = e["size"]
        assert size["rule"]["kind"] in sv.RULE_KINDS, cap
        labels = [v["label"] for v in size["variants"]]
        assert labels and len(set(labels)) == len(labels), cap
        assert all(re.fullmatch(r"[a-z0-9]+", label) for label in labels), cap
        maxes = [v["max"] for v in size["variants"]]
        assert maxes == sorted(maxes) and len(set(maxes)) == len(maxes), cap
        assert maxes[0] > size["base_max"], cap


def test_variant_prices_rise_with_size_start_above_the_base_and_stay_under_the_signer_cap():
    for cap, e in SIZED.items():
        prices = [v["price"] for v in e["size"]["variants"]]
        assert prices == sorted(prices), cap
        assert prices[0] >= e["price"], cap
        assert prices[-1] <= MAX_FIXED_PRICE_USD, cap


def test_variant_prices_follow_one_unit_cost_per_model():
    """Each variant is fal's cost of its largest request: unit cost x max (+ a fixed per-request fee), rounded up
    to a micro-dollar, and the base price is the same line at base_max. The line runs through the base and the
    largest variant, so every other point, including a two-variant model's smaller one, is checked against it."""
    for cap, e in SIZED.items():
        points = [(e["size"]["base_max"], e["price"])] + [(v["max"], v["price"]) for v in e["size"]["variants"]]
        (x0, y0), (x1, y1) = points[0], points[-1]
        unit = (y1 - y0) / (x1 - x0)
        fee = y0 - unit * x0
        assert unit > 0 and fee > -1e-5, cap
        for x, y in points[1:-1]:
            assert y == pytest.approx(unit * x + fee, abs=2e-6), (cap, x)


def test_variant_app_names_are_unique_and_never_a_model_name():
    names = [v["name"] for cap, e in SIZED.items() for v in sv.variants_of(cap, e)]
    assert len(set(names)) == len(names)
    assert not set(names) & set(MODELS)
    assert all("." not in n for n in names)


# --- sizing rules --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,want", [(8, 8), (8.5, 8.5), ("8", 8), ("8s", 8), (" 6s ", 6), (None, 5)]
)
def test_duration_reads_numbers_and_strings_and_falls_back_to_the_default(value, want):
    rule = {"kind": "duration", "param": "duration", "default": "5"}
    assert (
        sv.request_quantity(rule, {} if value is None else {"duration": value}) == want
    )


def test_duration_auto_is_the_largest_allowed():
    rule = {"kind": "duration", "param": "duration", "default": "auto", "auto": 15}
    assert sv.request_quantity(rule, {}) == 15
    assert sv.request_quantity(rule, {"duration": "auto"}) == 15


@pytest.mark.parametrize("bad", ["long", True, -3, 0, float("nan"), [5]])
def test_an_unreadable_duration_is_unknown_not_zero(bad):
    assert (
        sv.request_quantity(
            {"kind": "duration", "param": "duration", "default": 5}, {"duration": bad}
        )
        is None
    )


def test_frames_use_the_priced_frame_rate_not_the_callers():
    rule = {"kind": "frames", "param": "num_frames", "default": 121, "fps": 24}
    assert sv.request_quantity(rule, {"num_frames": 240, "frames_per_second": 60}) == 10
    assert sv.request_quantity(rule, {}) == pytest.approx(121 / 24)


def test_characters_count_text_or_dialogue_turns_in_thousands():
    rule = {"kind": "characters", "param": "text"}
    assert sv.request_quantity(rule, {"text": "x" * 1500}) == 1.5
    assert (
        sv.request_quantity(rule, {"turns": [{"text": "ab"}, {"text": "cde"}]}) == 0.005
    )
    assert sv.request_quantity(rule, {}) is None


def test_tokens_bound_the_prompt_by_utf8_bytes_plus_template_overhead_plus_max_tokens():
    rule = {"kind": "tokens", "default_max_tokens": 1024}
    overhead = sv.TOKEN_TEMPLATE_OVERHEAD
    assert sv.request_quantity(rule, {"prompt": "x" * 300}) == pytest.approx((overhead + 300 + 1024) / 1000)
    assert sv.request_quantity(
        rule, {"prompt": "x", "system_prompt": "yy", "max_tokens": 4000}
    ) == pytest.approx((overhead + 3 + 4000) / 1000)
    assert sv.request_quantity({"kind": "tokens"}, {"prompt": "x"}) is None  # no output bound


def test_tokens_count_token_dense_text_by_bytes_not_characters():
    """CJK and emoji can take more than one token per character; one token per UTF-8 byte is an upper bound."""
    rule = {"kind": "tokens", "default_max_tokens": 1024}
    cjk = "\u6f22" * 300  # 3 bytes each
    assert sv.request_quantity(rule, {"prompt": cjk}) == pytest.approx((sv.TOKEN_TEMPLATE_OVERHEAD + 900 + 1024) / 1000)
    assert sv.request_quantity(rule, {"prompt": "\U0001f600" * 10}) == pytest.approx(
        (sv.TOKEN_TEMPLATE_OVERHEAD + 40 + 1024) / 1000)


def test_tokens_are_unknown_when_media_or_a_non_text_prompt_is_sent():
    rule = {"kind": "tokens", "default_max_tokens": 1024}
    assert sv.request_quantity(rule, {"prompt": "x", "image_url": "https://a/b.png"}) is None
    assert sv.request_quantity(rule, {"prompt": "x", "audio_urls": ["https://a/b.wav"]}) is None
    assert sv.request_quantity(rule, {"prompt": ["x"]}) is None


@pytest.mark.parametrize("huge", [10**400, "1" + "0" * 400, 1e308 * 10])
def test_a_number_too_big_for_a_float_is_unknown_not_an_error(huge):
    assert sv.request_quantity({"kind": "duration", "param": "duration", "default": 5}, {"duration": huge}) is None


def test_megapixels_that_overflow_are_unknown_not_an_error():
    rule = {"kind": "megapixels", "default_image_size": "landscape_4_3"}
    assert sv.request_quantity(rule, {"image_size": {"width": 1e308, "height": 1e308}}) is None
    quantity = sv.request_quantity(rule, {"image_size": "square_hd", "num_images": 1e308})
    assert quantity is None or not sv.fits(quantity, 16)  # huge but finite: no variant covers it


def test_explicit_width_and_height_win_over_the_default_image_size():
    rule = {"kind": "megapixels", "default_image_size": "square_hd"}
    assert sv.request_quantity(rule, {"width": 2048, "height": 1536}) == 3
    assert sv.request_quantity(rule, {"width": 2048}) is None  # half a size: unknown, never the default
    assert sv.request_quantity(rule, {}) == 1


def test_an_unreadable_max_tokens_is_unknown_not_the_default():
    rule = {"kind": "tokens", "default_max_tokens": 1024}
    assert sv.request_quantity(rule, {"prompt": "x", "max_tokens": "long"}) is None
    assert sv.request_quantity(rule, {"prompt": "x", "max_tokens": 10**400}) is None


def test_a_base_app_never_fails_a_job_because_of_its_size_log(monkeypatch):
    meta = fal_app.with_variants(MODELS)["kling-o3-t2v"]
    assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": 10**400}) is None

    def boom(*_):
        raise RuntimeError("sizing bug")

    monkeypatch.setattr(sv, "request_quantity", boom)
    assert fal_app.size_refusal(meta, {"model_id": meta["model_id"], "duration": "5"}) is None


def test_megapixels_round_each_image_up_and_multiply_by_count():
    rule = {
        "kind": "megapixels",
        "default_image_size": "landscape_4_3",
        "default_num_images": 1,
    }
    assert sv.request_quantity(rule, {}) == 1  # 1024 x 768
    assert (
        sv.request_quantity(rule, {"image_size": "square_hd", "num_images": 3}) == 3
    )  # 1024 x 1024 is 1
    assert (
        sv.request_quantity(rule, {"image_size": {"width": 2048, "height": 1536}}) == 3
    )
    assert sv.request_quantity(rule, {"image_size": "nope"}) is None


def test_a_dearer_tier_does_not_fit_a_variant():
    row = SIZED["veo-t2v"]["size"]
    v = row["variants"][-1]
    assert sv.check(row, v, {"duration": "8s"})[0]
    assert sv.check(row, v, {"duration": "8s", "resolution": "720P"})[
        0
    ]  # case does not matter
    ok, _, reason = sv.check(row, v, {"duration": "8s", "resolution": "4k"})
    assert not ok and "resolution" in reason


# --- runner registration and size check ----------------------------------------------------------------------

def test_with_variants_adds_one_entry_per_variant_at_its_price():
    out = fal_app.with_variants(MODELS)
    v = sv.variants_of("kling-o3-t2v", MODELS["kling-o3-t2v"])[0]
    meta = out[v["name"]]
    assert meta["model_id"] == MODELS["kling-o3-t2v"]["model_id"]
    assert meta["price"] == v["price"] and meta["variant_of"] == "kling-o3-t2v"
    assert out["kling-o3-t2v"]["price"] == MODELS["kling-o3-t2v"]["price"]
    assert len(out) == len(MODELS) + sum(len(e["size"]["variants"]) for e in SIZED.values())


def test_an_operator_catalog_with_a_bad_size_block_fails_the_boot(tmp_path):
    for size in ({"rule": {"kind": "weight"}, "variants": []},
                 {"rule": {"kind": "duration"}, "variants": [{"label": "5s", "max": 5}]},
                 {"rule": {"kind": "duration"}, "variants": [{"label": "5.5s", "max": 5.5, "price": 1}]}):
        path = tmp_path / "models.json"
        path.write_text(json.dumps({"models": {"m": {"model_id": "fal-ai/m", "price": 0.1, "size": size}}}))
        with pytest.raises(SystemExit):
            fal_app._load_models(path, required=True)


def test_the_size_is_checked_on_the_arguments_fal_will_receive():
    """A catalog default or fixed argument applies before the check: omitting duration cannot pass as the rule's
    default when the catalog would send a longer one."""
    base = {"model_id": "fal-ai/m", "price": 0.1, "default_args": {"duration": "10"},
            "size": {"rule": {"kind": "duration", "param": "duration", "default": "5"}, "base_max": 1,
                     "variants": [{"label": "5s", "max": 5, "price": 0.5}, {"label": "10s", "max": 10, "price": 1}]}}
    catalog = fal_app.with_variants({"m": base})
    refusal = fal_app.size_refusal(catalog["m--5s"], {"model_id": "fal-ai/m", "prompt": "p"})
    assert refusal and refusal["quantity"] == 10
    assert fal_app.size_refusal(catalog["m--10s"], {"model_id": "fal-ai/m", "prompt": "p"}) is None
    fixed = fal_app.with_variants({"m": {**base, "default_args": {}, "extra_args": {"duration": "10"}}})
    assert fal_app.size_refusal(fixed["m--5s"], {"model_id": "fal-ai/m", "duration": "5"})["quantity"] == 10


class Provider:
    def __init__(self):
        self.calls = 0

    async def submit(self, *a, **k):
        self.calls += 1
        raise RuntimeError("provider not reachable in this test")


VARIANT = sv.variants_of("kling-o3-t2v", MODELS["kling-o3-t2v"])[1]  # 8 s
MODEL_ID = MODELS["kling-o3-t2v"]["model_id"]


@pytest_asyncio.fixture
async def runner(monkeypatch):
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    reg = SimpleNamespace(runner_id="r", stop_session=AsyncMock(), close=AsyncMock())
    registered = {}

    async def register_runner(*args, app, **kwargs):
        registered[app] = kwargs["price"]
        if app == fal_app.APP_PREFIX + VARIANT["name"]:
            reg.reserve = kwargs["on_session_reserve"]
            return reg
        return SimpleNamespace(runner_id="other", close=AsyncMock())

    catalog = fal_app.with_variants({"kling-o3-t2v": MODELS["kling-o3-t2v"]})
    args = SimpleNamespace(orchestrator="unused", orchSecret="unused", runner_url="unused", price=0, capacity=1)
    app = fal_app.create_app(args, catalog, lease_s=5, register_runner=register_runner)
    client = TestClient(TestServer(app), headers={"Livepeer-Session-Id": "s", "Livepeer-Runner-Route": "r"})
    await client.start_server()
    reg.reserve(SimpleNamespace(session_id="s"))
    try:
        yield provider, client, registered
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_each_variant_registers_at_its_own_price(runner):
    _, _, registered = runner
    assert registered[fal_app.APP_PREFIX + VARIANT["name"]] == VARIANT["price"]
    assert registered[fal_app.APP_PREFIX + "kling-o3-t2v"] == MODELS["kling-o3-t2v"]["price"]


@pytest.mark.asyncio
async def test_the_runner_refuses_a_request_above_its_variant_before_calling_fal(runner):
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "10"})
    assert resp.status == 413
    body = await resp.json()
    assert body["code"] == "size_above_variant" and body["quantity"] == 10 and body["max"] == 8
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_the_runner_refuses_an_unknown_size(runner):
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "long"})
    assert resp.status == 413 and provider.calls == 0


@pytest.mark.asyncio
async def test_the_runner_accepts_a_request_within_its_variant(runner):
    _, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "8"})
    assert resp.status == 202


def test_size_refusal_passes_a_base_capability_and_logs_its_size(caplog):
    meta = fal_app.with_variants(MODELS)["kling-o3-t2v"]
    with caplog.at_level("INFO", logger="fal-app"):
        assert fal_app.size_refusal(meta, {"duration": "12"}) is None
    assert "quantity=12" in caplog.text


def test_dockerfile_copies_the_sizing_module():
    assert "fal-app/size_variants.py" in (HERE / "Dockerfile").read_text()
    # The build context is an allowlist: a file it does not name is not there to copy.
    assert "!fal-app/size_variants.py" in (HERE.parent / ".dockerignore").read_text().splitlines()


def test_the_runtime_context_carries_the_sizing_module():
    assert '"size_variants.py"' in (HERE.parent / "runtime-app" / "prepare.py").read_text()


def test_fal_toml_stays_within_control_centers_app_limit():
    """Control Center refuses a definition with more than 256 apps (control-center schema/v1.go). fal.toml lists every
    model plus every variant, so only the busiest size-priced models carry variants until that limit is raised."""
    apps = len(MODELS) + sum(len(e["size"]["variants"]) for e in SIZED.values())
    assert apps <= 256, f"fal.toml would list {apps} apps; Control Center allows 256"
