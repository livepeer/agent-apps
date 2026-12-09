"""Size variants (LPA-819): sizing rules, variant prices and the runner's size check.

The files size_variants.py, size_variants_spec.json, build_variants.py, catalogue-prices.json and sync_prices.py are
copies of simple-infra agent-fleet/images/fal-app (the fleet's fal-app); keep them identical.

Run:  python -m pytest fal-app/test_size_variants.py -q
"""
import json
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from test_fal_app import fal_app

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_variants  # noqa: E402
import size_variants as sv  # noqa: E402

VARIANTS = json.loads((HERE / "variants.json").read_text())["variants"]
CATALOGUE = json.loads((HERE / "catalogue-prices.json").read_text())["prices"]
MODELS = json.loads((HERE / "models.json").read_text())["models"]


# --- generated files -------------------------------------------------------------------------------------------


def test_variants_json_is_built_from_its_inputs():
    """A hand edit, or a catalogue re-export that was not rebuilt, fails here."""
    assert build_variants.main(["--check"]) == 0, "run fal-app/build_variants.py"


def test_every_variant_pays_at_least_fal_cost_of_any_request_it_accepts():
    """The point of LPA-819: the fixed price covers fal's bill for the largest request the runner lets through,
    and never exceeds what the signer will pay."""
    for cap, row in VARIANTS.items():
        entry = CATALOGUE[cap]
        prices = [v["price"] for v in row["variants"]]
        assert prices == sorted(prices), cap
        assert prices[0] >= MODELS[cap]["price"], cap
        for v in row["variants"]:
            assert v["price"] >= sv.cost_of(entry, v["max"]) - 1e-9, v["name"]
            assert v["price"] <= build_variants.MAX_FIXED_PRICE_USD, v["name"]
            assert v["max"] > row["base_max"], v["name"]
            assert "." not in v["name"] and v["name"].startswith(cap + sv.VARIANT_SEP)


def test_every_size_priced_capability_is_covered_or_has_a_reason():
    """A capability whose default call costs more than its network price is size-priced. Each one either has
    variants or is listed, with a reason, as not covered, so none is left out silently."""
    spec = json.loads((HERE / "size_variants_spec.json").read_text())
    covered, not_covered = set(spec["spec"]), spec["not_covered"]
    assert not covered & set(not_covered)
    size_priced = {
        k
        for k, e in CATALOGUE.items()
        if e["default_per_call_usd"] > e["per_call_usd"] * 1.01
    }
    assert size_priced <= covered | set(not_covered), sorted(
        size_priced - covered - set(not_covered)
    )
    assert all(reason.strip() for reason in not_covered.values())


def test_a_variant_dearer_than_the_signer_cap_is_left_out():
    spec = {
        "spec": {
            "veo-t2v": {
                "rule": {"kind": "duration", "param": "duration", "default": "8s"},
                "maxes": [6, 8, 100],
            }
        }
    }
    built = build_variants.build(spec, {"prices": CATALOGUE}, {"models": MODELS})
    assert [v["max"] for v in built["variants"]["veo-t2v"]["variants"]] == [6, 8]


def test_a_spec_for_an_unregistered_capability_is_refused():
    with pytest.raises(ValueError, match="does not register"):
        build_variants.build(
            {"spec": {"nope": {"rule": {"kind": "duration"}, "maxes": [5]}}},
            {"prices": CATALOGUE},
            {"models": MODELS},
        )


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


def test_tokens_count_prompt_conservatively_plus_max_tokens():
    rule = {"kind": "tokens", "default_max_tokens": 1024}
    assert sv.request_quantity(rule, {"prompt": "x" * 300}) == pytest.approx(
        (100 + 1024) / 1000
    )
    assert sv.request_quantity(
        rule, {"prompt": "x", "system_prompt": "yy", "max_tokens": 4000}
    ) == pytest.approx(4.001)
    assert (
        sv.request_quantity({"kind": "tokens"}, {"prompt": "x"}) is None
    )  # no output bound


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
    row = VARIANTS["veo-t2v"]
    v = row["variants"][-1]
    assert sv.check(row, v, {"duration": "8s"})[0]
    assert sv.check(row, v, {"duration": "8s", "resolution": "720P"})[
        0
    ]  # case does not matter
    ok, _, reason = sv.check(row, v, {"duration": "8s", "resolution": "4k"})
    assert not ok and "resolution" in reason


# --- sdk-service pick ----------------------------------------------------------------------------------------


def test_pick_takes_the_smallest_covering_variant():
    row = VARIANTS["kling-o3-t2v"]
    assert sv.pick(row, {"duration": "7"}) == ("kling-o3-t2v--8s", 7)
    assert sv.pick(row, {"duration": "5"}) == ("kling-o3-t2v--5s", 5)
    assert sv.pick(row, {"duration": "15"}) == ("kling-o3-t2v--15s", 15)


def test_pick_keeps_the_base_when_the_base_price_already_covers_the_job():
    row = VARIANTS["kling-o3-t2v"]
    assert sv.pick(row, {"duration": "3"}) == (None, 3)


def test_pick_skips_a_variant_no_host_offers_and_falls_back_to_the_base():
    row = VARIANTS["kling-o3-t2v"]
    assert sv.pick(row, {"duration": "7"}, offered={"kling-o3-t2v--10s"}) == (
        "kling-o3-t2v--10s",
        7,
    )
    assert sv.pick(row, {"duration": "7"}, offered=set()) == (None, 7)


def test_pick_keeps_the_base_for_unknown_size_dearer_tier_or_above_every_variant():
    assert sv.pick(VARIANTS["kling-o3-t2v"], {"duration": "long"}) == (None, None)
    assert sv.pick(VARIANTS["veo-t2v"], {"duration": "8s", "resolution": "4k"}) == (
        None,
        None,
    )
    assert sv.pick(VARIANTS["kling-o3-t2v"], {"duration": "99"}) == (None, 99)


# --- runner registration and size check ----------------------------------------------------------------------

def test_variants_are_off_unless_the_flag_is_set(monkeypatch):
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    assert not fal_app.size_variants_enabled()
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    assert fal_app.size_variants_enabled()


def test_with_variants_adds_one_entry_per_variant_at_its_price():
    out = fal_app.with_variants(MODELS)
    v = VARIANTS["kling-o3-t2v"]["variants"][0]
    meta = out[v["name"]]
    assert meta["model_id"] == MODELS["kling-o3-t2v"]["model_id"]
    assert meta["price"] == v["price"] and meta["variant_of"] == "kling-o3-t2v"
    assert out["kling-o3-t2v"]["price"] == MODELS["kling-o3-t2v"]["price"]
    assert len(out) == len(MODELS) + sum(len(r["variants"]) for r in VARIANTS.values())


def test_with_variants_adds_none_when_the_table_is_unreadable(tmp_path):
    assert fal_app.with_variants(MODELS, tmp_path / "missing.json") == MODELS


class Provider:
    def __init__(self):
        self.calls = 0

    async def submit(self, *a, **k):
        self.calls += 1
        raise RuntimeError("provider not reachable in this test")


VARIANT = VARIANTS["kling-o3-t2v"]["variants"][1]  # 8 s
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
    provider, client, _ = runner
    resp = await client.post("/generate", json={"model_id": MODEL_ID, "prompt": "p", "duration": "8"})
    assert resp.status == 202


def test_size_refusal_passes_a_base_capability_and_logs_its_size(caplog):
    meta = fal_app.with_variants(MODELS)["kling-o3-t2v"]
    with caplog.at_level("INFO", logger="fal-app"):
        assert fal_app.size_refusal(meta, {"duration": "12"}) is None
    assert "quantity=12" in caplog.text


def test_dockerfile_copies_the_sizing_module_and_table():
    df = (HERE / "Dockerfile").read_text()
    assert "fal-app/size_variants.py" in df and "fal-app/variants.json" in df


def test_the_runtime_context_carries_the_sizing_module_and_table():
    prepare = (HERE.parent / "runtime-app" / "prepare.py").read_text()
    assert '"size_variants.py"' in prepare and '"variants.json"' in prepare
