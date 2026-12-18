"""LPA-850 owner decision 2026-12-15: an LCC (Control Center) host with FAL_SIZE_VARIANTS unset behaves exactly as
on agent-apps main 6e8f523, and the fleet path with the flag on stays simple-infra a21f636c's phase-2 runner.

testdata/lcc-main-6e8f523.json holds main's own results (main's fal-app size_refusal and build_input on main's
catalog), generated once from that commit.

Run:  python -m pytest fal-app/test_lcc_parity.py -q
"""
import ast
import hashlib
import json
import logging
import pathlib
from types import SimpleNamespace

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
    return fal_app.size_check(meta, payload)


class _Logs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(f"{record.levelname} {record.getMessage()}")


@pytest.fixture
def logs():
    handler, level, propagate = _Logs(), fal_app.log.level, fal_app.log.propagate
    fal_app.log.addHandler(handler)
    fal_app.log.setLevel(logging.DEBUG)
    fal_app.log.propagate = False
    yield handler.lines
    fal_app.log.removeHandler(handler)
    fal_app.log.setLevel(level)
    fal_app.log.propagate = propagate


@pytest.fixture(autouse=True)
def _flag_unset(monkeypatch):
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)


# Main's phase-1 app names that LPA-819 v5's 30-day placement no longer keeps (dropped, never renamed or reused for
# another size): an LCC host no longer registers them, so main's golden cases for them do not apply.
# 2026-12-17 catalog change: pixverse-transition--15s (C1 now priced by resolution, so its rungs moved) and
# mirelo-sfx--60s (fal withdrew Mirelo SFX 1.6: retired) and seedance-mini-ref2v--15s (Seedance 2.0 Mini retired
# 2026-12-18 for Kling O3) are no longer registered either.
DROPPED_PHASE1 = {"kling-v3-turbo-i2v--5s", "seedance-25-i2v--5s", "sonilo-t2m--60s", "veo-t2v--6s",
                  "mirelo-sfx--60s", "pixverse-transition--15s", "seedance-mini-ref2v--15s"}


def test_the_dropped_phase1_names_are_not_registered_and_every_other_golden_app_is():
    apps = {c["app"] for c in GOLDEN["cases"]}
    assert DROPPED_PHASE1 <= apps and not DROPPED_PHASE1 & set(MANAGED)
    assert apps - DROPPED_PHASE1 <= set(MANAGED)


@pytest.mark.parametrize("case", [c for c in GOLDEN["cases"] if c["app"] not in DROPPED_PHASE1],
                         ids=lambda c: f"{c['app']}:{c['payload'].get('duration')}")
def test_lcc_refusals_fal_arguments_and_log_lines_equal_main(case, logs):
    meta = MANAGED[case["app"]]
    assert not fal_app.size_checked(meta)  # no phase-2 check, no `size over base`, no default injection
    assert fal_app.build_input(case["payload"], meta) == case["fal_args"]
    logs.clear()
    assert _lcc_refusal(meta, case["payload"]) == case["refusal"]
    assert logs == case["log"]


def test_lcc_base_apps_are_never_checked_and_get_no_fal_defaults():
    main_sized = set(json.loads((HERE / "lcc-main-sizes.json").read_text())["models"])
    assert {n for n, m in MANAGED.items() if m.get("main_size")} == main_sized - {"mirelo-sfx", "seedance-mini-ref2v"}  # retired 12-17, 12-18
    for name, meta in MANAGED.items():
        if "variant" not in meta:
            assert not meta.get("sized") and not meta.get("managed_variant"), name
            assert _lcc_refusal(meta, {"model_id": meta.get("model_id"), "duration": 10**6}) is None, name
    flux = MANAGED["flux-dev"]
    assert "image_size" not in fal_app.build_input({"model_id": flux["model_id"], "prompt": "p"}, flux)


# LPA-819 v5: the variants whose size is an input file's length (rule `input` or `sum`, or a rule that reads
# `inputs`, or an input's megapixels): fal-app cannot measure the file. The host-pay rule (2026-12-16) gives these
# models many rungs, so the set is derived from the rule kinds rather than listed (204 apps on this ladder).
def _input_sized(rule: dict) -> bool:
    return rule["kind"] in ("input", "sum") or bool(rule.get("inputs")) or rule.get("input_unit") == "megapixels"


NEVER_ON_LCC = {v["name"] for c, e in MODELS.items() if isinstance(e.get("size"), dict) and "rule" in e["size"]
                and _input_sized(e["size"]["rule"]) for v in sv.variants_of(c, e)}


def test_new_input_length_variants_are_not_served_on_lcc():
    """fal-app cannot measure an input file, so main's check would refuse every request on these new apps: an LCC
    host does not register or list them (none existed on main). Their route numbers stay reserved."""
    every = {v["name"] for c, e in MODELS.items() for v in sv.variants_of(c, e)}
    # 204, less 12 input-sized rungs retired (LPA-819 d2); 203 after 2026-12-17 (Muse v2v/extend rungs in; the
    # retired caps' input-sized rungs out)
    assert len(NEVER_ON_LCC) == 203 and NEVER_ON_LCC <= every
    assert not NEVER_ON_LCC & set(MANAGED)
    assert {n for n in every - set(MANAGED)} == NEVER_ON_LCC


def test_an_lcc_top_rung_refuses_above_its_max():
    meta = MANAGED["minimax-h3-t2v--2k15s"]
    assert _lcc_refusal(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "2K", "duration": 15}) is None
    body = _lcc_refusal(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "2K", "duration": 20})
    assert set(body) == MAIN_BODY_KEYS and body["quantity"] == 20 and body["max"] == 15
    assert body["error"] == "request too large for this offering: the request is 20 units, above this variant's 15"
    # Just above the model's own max (ABOVE_MAX): the max reported is the model's 15, not what the price covers.
    body = _lcc_refusal(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "2K", "duration": 15.01})
    assert body["max"] == 15 and body["error"].endswith("above this variant's 15")


def test_a_new_lcc_variant_refuses_what_its_price_does_not_cover_and_an_unrated_tier():
    meta = MANAGED["kling-o3-i2v--6s"]
    ok = {"model_id": meta["model_id"], "prompt": "p", "image_url": "https://x/a.png", "duration": "6"}
    assert _lcc_refusal(meta, ok) is None
    body = _lcc_refusal(meta, {**ok, "duration": "8"})
    assert body["quantity"] == 8 and body["max"] == pytest.approx(6)
    tiered = MANAGED["seedance-25-i2v--480p7s"]  # host-pay rule rung (2026-12-16); minimax-h3-t2v--768p10s is gone
    body = _lcc_refusal(tiered, {"model_id": tiered["model_id"], "prompt": "p", "image_url": "https://x/a.png",
                                 "resolution": "4K", "duration": 6})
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


SHARED_VARIANTS = {"kling-o3-i2v--5s", "kling-o3-i2v--8s", "kling-o3-i2v--15s", "kling-o3-ref2v--15s",
                   "kling-o3-t2v--15s", "kling-v3-turbo-i2v--15s",
                   "sonilo-t2m--600s",
                   # LPA-819 v5: rungs again at their phase-1 job
                   "eleven-v4-tts--5000c", "eleven-v4-turbo-tts--5000c", "flux-dev--16mp", "flux-schnell--16mp",
                   "gemini-38-flash-tts--5000c"}


def test_the_standalone_image_serves_mains_shared_variants_with_mains_check(monkeypatch):
    """fal-app main() with the flag unset registers what main registered for the variants main and this
    release share, and checks them as main did."""
    seen = {}
    monkeypatch.setattr(fal_app, "_parse_args", lambda: SimpleNamespace(models=None, host="h"))
    monkeypatch.setattr(fal_app, "create_app", lambda args, catalog, override=None: seen.setdefault("c", catalog))
    monkeypatch.setattr(fal_app.web, "run_app", lambda *a, **k: None)
    fal_app.main()
    catalog = seen.pop("c")
    assert SHARED_VARIANTS <= set(catalog) and not NEVER_ON_LCC & set(catalog)
    for case in GOLDEN["cases"]:
        if case["app"] in SHARED_VARIANTS:
            meta = catalog[case["app"]]
            assert meta.get("managed_variant") and not meta.get("sized")
            assert fal_app.size_check(meta, case["payload"]) == case["refusal"]
    assert all("phase1_max" in catalog[n]["variant"] for n in SHARED_VARIANTS)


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
