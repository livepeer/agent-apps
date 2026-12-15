"""LPA-850 owner decision 2026-12-15: an LCC (Control Center) host with FAL_SIZE_VARIANTS unset behaves exactly as
on agent-apps main 6e8f523, and the fleet path with the flag on stays simple-infra a21f636c's phase-2 runner.

testdata/lcc-main-6e8f523.json holds main's own results (main's fal-app size_refusal and build_input on main's
catalog), generated once from that commit.

Run:  python -m pytest fal-app/test_lcc_parity.py -q
"""
import ast
import hashlib
import json
import pathlib

import pytest

from test_fal_app import fal_app
import size_variants as sv

HERE = pathlib.Path(__file__).resolve().parent
GOLDEN = json.loads((HERE / "testdata" / "lcc-main-6e8f523.json").read_text())
MODELS = fal_app._load_models(HERE / "models.json")
MANAGED = fal_app.managed_variants(MODELS)
MAIN_BODY_KEYS = {"error", "model_id", "code", "variant", "max", "quantity"}


def _lcc_refusal(meta, payload):
    """What add_fal_routes' validate does on an LCC host with the flag unset."""
    if fal_app.size_checked(meta):
        return fal_app.size_refusal(meta, payload)
    if meta.get("managed_variant"):
        return fal_app.managed_size_refusal(meta, payload)
    return None


@pytest.fixture(autouse=True)
def _flag_unset(monkeypatch):
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=lambda c: f"{c['app']}:{c['payload'].get('duration')}")
def test_lcc_refusals_and_fal_arguments_equal_main(case):
    meta = MANAGED[case["app"]]
    assert not fal_app.size_checked(meta)  # no phase-2 check, no `size over base`, no default injection
    assert fal_app.build_input(case["payload"], meta) == case["fal_args"]
    assert _lcc_refusal(meta, case["payload"]) == case["refusal"]


def test_lcc_base_apps_are_never_checked_and_get_no_fal_defaults():
    for name, meta in MANAGED.items():
        if "variant" not in meta:
            assert not meta.get("sized") and not meta.get("managed_variant"), name
            assert _lcc_refusal(meta, {"model_id": meta.get("model_id"), "duration": 10**6}) is None, name
    flux = MANAGED["flux-dev"]
    assert "image_size" not in fal_app.build_input({"model_id": flux["model_id"], "prompt": "p"}, flux)


def test_an_lcc_input_length_variant_refuses_an_unmeasured_input_with_mains_body():
    meta = MANAGED["lipsync--6s"]
    body = _lcc_refusal(meta, {"model_id": meta["model_id"], "video_url": "https://x/a.mp4",
                               "audio_url": "https://x/a.mp3"})
    assert set(body) == MAIN_BODY_KEYS and body["code"] == "size_above_variant" and body["quantity"] is None
    assert body["error"] == "request too large for this offering: the request size cannot be worked out"


def test_an_lcc_top_rung_refuses_above_its_max():
    meta = MANAGED["minimax-h3-t2v--2k15s"]
    assert _lcc_refusal(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "2K", "duration": 15}) is None
    body = _lcc_refusal(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "2K", "duration": 20})
    assert set(body) == MAIN_BODY_KEYS and body["quantity"] == 20 and body["max"] == pytest.approx(15)
    assert body["error"] == "request too large for this offering: the request is 20 units, above this variant's 15"


def test_a_new_lcc_variant_refuses_what_its_price_does_not_cover_and_an_unrated_tier():
    meta = MANAGED["kling-o3-i2v--6s"]
    ok = {"model_id": meta["model_id"], "prompt": "p", "image_url": "https://x/a.png", "duration": "6"}
    assert _lcc_refusal(meta, ok) is None
    body = _lcc_refusal(meta, {**ok, "duration": "8"})
    assert body["quantity"] == 8 and body["max"] == pytest.approx(6)
    tiered = MANAGED["minimax-h3-t2v--768p6s"]
    body = _lcc_refusal(tiered, {"model_id": tiered["model_id"], "prompt": "p", "resolution": "4K", "duration": 6})
    assert body["quantity"] is None and "resolution must be one of" in body["error"]


@pytest.mark.asyncio
async def test_an_lcc_route_answers_413_with_mains_body(monkeypatch):
    from test_size_variants import Provider, _client

    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    case = next(c for c in GOLDEN["cases"] if c["app"] == "kling-o3-i2v--15s" and c["refusal"])
    catalog = fal_app.managed_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    client, _ = await _client(catalog, case["app"])
    try:
        resp = await client.post("/generate", json=case["payload"])
        assert resp.status == 413 and await resp.json() == case["refusal"] and provider.calls == 0
    finally:
        await client.close()


def test_with_the_flag_on_an_lcc_host_runs_the_fleet_phase2_check(monkeypatch):
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    fleet = fal_app.with_variants(MODELS)
    assert all(fleet[n].get("sized") for n in fleet if "variant" in fleet[n])
    assert fal_app.size_checked(MANAGED["kling-o3-i2v--15s"])


# The fleet's size functions, byte for byte as simple-infra a21f636c agent-fleet/images/fal-app/app.py.
SIMPLE_INFRA_A21F636C = {
    "size_variant_selection": "ddea41a1b055d2ac",
    "size_variants_enabled": "f756ac5c6515ecf1",
    "with_variants": "be8a3f26893ebd4d",
    "_fmt": "2e0d417acf273c45",
    "size_refusal": "ca10404319fc797d",
    "build_input": "ac50dea3eafafa0a",
    "billed_units": "11982d5260dd9b73",
    "log_billed": "75c210b1a9b0f7fe",
}


def test_the_fleet_size_path_is_simple_infras_byte_for_byte():
    src = (HERE / "app.py").read_text()
    found = {n.name: ast.get_source_segment(src, n) for n in ast.parse(src).body
             if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    got = {name: hashlib.sha256(found[name].encode()).hexdigest()[:16] for name in SIMPLE_INFRA_A21F636C}
    assert got == SIMPLE_INFRA_A21F636C
