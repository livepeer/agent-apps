"""LPA-819 phase 2 (W5): the rate table and the price ladders it generates. No host is paid less than fal bills.

Run:  python -m pytest prices/test_rates.py -q
"""
import json
import math
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import size_variants as sv  # noqa: E402
import sync_prices  # noqa: E402

RATES = json.loads((HERE / "rates.json").read_text())
MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
import build_schemas  # noqa: E402

SCHEMA = build_schemas.trimmed(json.loads((HERE / "inputs" / "fal-input-schemas.json").read_text()))
CATALOGUE = json.loads((HERE / "inputs" / "catalogue-prices.json").read_text())
PRICED = RATES["models"]

# The most one call can carry: the signer's $16 and 0.015 ETH of tickets ($15 at ETH >= $1,000) on node v1.0.13.
MAX_APP_USD = 15.00


def _jobs(cap):
    return list(br._jobs(PRICED[cap]))


SIZES = json.loads((HERE / "size_variants.json").read_text()) if (HERE / "size_variants.json").exists() else {}


def _cheapest_covering(cap, cost):
    """The cheapest app whose price covers `cost`: the model's own, or a shared price-step app (LPA-819 d2), which
    covers what its own top app does not (fal-billing eval: ltx at its real output size)."""
    shared = [(name, p) for name, p in sv.shared_ladder(SIZES) if sv.covers(p, cost)] \
        if cap in sv.shared_models(SIZES) else []
    apps = sorted(sv.covering(cap, MODELS[cap], cost) + shared, key=lambda a: a[1])
    return apps[0] if apps else None


# --- generated files are what the generators produce -----------------------------------------------------------


def test_rates_json_is_what_build_rates_generates():
    assert br.main(["--check"]) == 0, "rates.json differs from a fresh build; run build_rates.py"


def test_models_json_and_sdk_size_variants_json_are_what_sync_prices_generates():
    """Byte-for-byte: no price or size block is ever hand-typed in models.json or size_variants.json."""
    assert sync_prices.main(["--check"]) == 0, "run sync_prices.py"


def test_the_sdk_table_carries_every_sized_model_with_its_catalog_arguments():
    table = json.loads((HERE / "size_variants.json").read_text())["models"]
    assert set(table) == {cap for cap, e in MODELS.items() if "size" in e}
    for cap, entry in table.items():
        assert entry["size"] == MODELS[cap]["size"], cap
        for key in sync_prices.CATALOG_ARGS:
            assert entry.get(key) == MODELS[cap].get(key), (cap, key)


# --- every model is priced by size, or refused --------------------------------------------------------------------


def test_every_model_has_a_size_rule_and_base_max_or_is_an_exception():
    for cap, e in MODELS.items():
        size = e.get("size")
        assert size, f"{cap}: no size block (every fal model is priced by size or listed as an exception)"
        if size.get("exception"):
            assert set(size) == {"exception"} and cap in RATES["exceptions"], cap
            continue
        assert size["rule"]["kind"] in sv.RULE_KINDS and "base_max" in size and size["max"] > 0, cap


def test_every_exception_model_keeps_todays_app_and_price():
    """No regression (owner, 2026-12-11): a model whose cost cannot be proven keeps its base app at today's price,
    gets no variant and is never refused (sdk-service logs it `size unpriced`)."""
    assert RATES["exceptions"], "the exception list is empty"
    for cap, reason in RATES["exceptions"].items():
        assert isinstance(reason, str) and len(reason) > 10, cap
        assert " " not in cap and cap not in PRICED, cap
        assert MODELS[cap]["size"] == {"exception": reason}, cap
        assert sv.request_cost(MODELS[cap]["size"], {}) == (None, None, sv.EXCEPTION), cap
        assert sv.variants_of(cap, MODELS[cap]) == [], cap


def test_the_exception_models_are_the_ones_with_no_provable_cost():
    assert set(RATES["exceptions"]) == {
        "bria-video-bg-remove-rt", "flux-2-lora-training", "flux-3-draft-enhance", "flux-portrait-lora-training",
        "gemini-image", "gemini-text", "marlin-video", "nemotron-omni-audio", "nemotron-omni-video",
        "nemotron-omni-vision", "qwen-2512-lora-training", "seed-audio", "wan-22-i2v-lora-training",
        "wan-22-t2v-lora-training", "wan-vace-outpaint", "whisper-word", "wizper",
    }


def test_every_unrated_tier_has_a_reason_and_fails_closed():
    """A tier value with no established rate (no traffic in 30 days) is refused."""
    for key, reason in RATES["unverified"].items():
        assert isinstance(reason, str) and len(reason) > 10, key
        cap, _, tier = key.partition(" ")
        assert tier, f"{key}: a whole model belongs in exceptions"
        param, _, value = tier.partition("=")
        size = MODELS[cap]["size"]
        cost, _, reason_code = sv.request_cost(size, {param: value}, quantity=1.0)
        assert cost is None and reason_code == sv.UNPRICED, key


def test_a_cost_never_carries_the_agents_margin():
    """Every input amount is a provider cost (LPA-855): a flat model's unit rate is the catalogue's unit_usd,
    unchanged, with no margin divided out or added."""
    for cap, rec in PRICED.items():
        row = CATALOGUE["prices"][cap]
        unit = rec["cost"].get("unit_usd")
        if unit is None or rec["cost"].get("options"):
            continue
        assert unit == pytest.approx(row["unit_usd"], rel=1e-9), cap
        assert "margin_pct" not in row and "display_price_usd" not in row, cap


# --- injected defaults are fal's -------------------------------------------------------------------------------


def test_every_injected_default_is_fals_schema_default():
    """fal's default, except a duration fal defaults to "auto" (no cost): 5 s where fal offers it, else fal's
    shortest length (LPA-819 v5), recorded with its reason as the rule's default_why."""
    for cap, e in MODELS.items():
        for name, value in (e.get("size") or {}).get("defaults", {}).items():
            field = SCHEMA[cap]["fields"].get(name)
            assert field is not None and "default" in field, (cap, name)
            if field["default"] == "auto" and name == PRICED[cap]["rule"].get("param"):
                assert value in field["enum"] and value != "auto", (cap, name, value)
                assert PRICED[cap]["rule"]["default_why"], cap
                assert sv._number(value) == 5 or sv._number(value) == min(
                    sv._number(v) for v in field["enum"] if sv._number(v) is not None), (cap, value)
            else:
                assert field["default"] == value, (cap, name, value, field["default"])


def test_the_default_tier_of_every_tiered_model_is_priced():
    for cap, e in MODELS.items():
        tier = ((e.get("size") or {}).get("cost") or {}).get("tier")
        if not tier:
            continue
        value = e["size"]["defaults"].get(tier["param"])
        assert value is not None or "absent" in tier, cap
        assert sv._tier_rate(tier, value) is not None, (cap, value)  # None: the `absent` rate
        # The tier never makes a default request unpriced (its size may still need an input, e.g. a video).
        assert sv.request_cost(e["size"], {})[2] != sv.UNPRICED, cap


def test_a_tier_value_fal_accepts_is_priced_or_listed_unverified():
    for cap, e in MODELS.items():
        tier = ((e.get("size") or {}).get("cost") or {}).get("tier")
        if not tier:
            continue
        for value in SCHEMA[cap]["fields"].get(tier["param"], {}).get("enum") or []:
            if sv._tier_rate(tier, value) is None:
                assert f"{cap} {tier['param']}={value}" in RATES["unverified"], (cap, value)


# --- the ladders: every payable job has an app that covers it, none above the ceiling ----------------------------


def test_no_app_is_priced_above_the_payment_ceiling():
    for cap, e in MODELS.items():
        for name, price in (sv.ladder(cap, e) if "price" in e else []):
            assert price <= MAX_APP_USD + sv.EPSILON, (name, price)


def test_every_app_price_covers_the_cost_of_the_job_it_is_named_for():
    for cap, rec in PRICED.items():
        size = MODELS[cap]["size"]
        prices = {v["label"]: v["price"] for v in size["variants"]}
        for app in rec["apps"]:
            cost, _, reason = sv.request_cost(size, dict(app["args"]), quantity=app["quantity"])
            assert reason is None and sv.covers(prices[app["label"]], cost), (cap, app["label"])
        if "price" not in rec["base"]:
            cost, _, _ = sv.request_cost(size, dict(rec["base"]["args"]), quantity=rec["base"]["quantity"])
            assert sv.covers(MODELS[cap]["price"], cost), cap


OFFERED = br.offered_caps({"models": {c: {"capacity": MODELS[c].get("capacity")} for c in MODELS}}, PRICED)
RUNGS = json.loads(br.RUNGS.read_text())


def test_every_payable_job_of_an_offered_model_has_an_app_whose_price_covers_it():
    """Invariant H on every offered model: for every job we allow and can pay, some app's price is at least fal's
    cost of it (the top app is the largest payable job)."""
    for cap in OFFERED:
        for cost, quantity, args in _jobs(cap):
            if cost <= MAX_APP_USD + sv.EPSILON:
                assert _cheapest_covering(cap, cost), (cap, quantity, args, cost)


def test_the_apps_are_the_placed_rungs_and_a_model_not_offered_keeps_its_base_app_alone():
    """LPA-819 v5: an offered model's apps are exactly its rungs in inputs/rungs-v5.json (placed from 30 days of
    jobs); a model not offered, or retired, registers its base app alone, at main's price."""
    for cap, rec in PRICED.items():
        if cap in OFFERED:
            row = RUNGS["models"][cap]
            assert MODELS[cap]["price"] == row["base"]["price"], cap
            assert [(v["label"], v["price"]) for v in MODELS[cap]["size"]["variants"]] == \
                [(v["label"], v["price"]) for v in row["variants"]
                 if sv.variant_name(cap, v["label"]) not in br.RETIRED], cap  # less the retired rungs (d2)
        else:
            assert rec["apps"] == [] and MODELS[cap]["size"]["variants"] == [], cap
            rounded = rec["base"]["rule"].endswith("rounded up to the micro-dollar")
            assert "catalogue_price" not in rec["base"] or rounded, cap


# The old check that a job's app is at most max(5 x its cost, $0.25) (the Console allocation per attempt) is gone:
# under plan v5 the Console allocates from the app's price, so a wide step between placed rungs is never refused.


def test_a_job_above_the_ceiling_has_no_app():
    """At $15 an app every model keeps fal's own max (no max is lowered to fit one payment); a job above the max is
    refused, and a cost above one payment has no covering app."""
    assert "max_lowered_from" not in json.dumps(RATES)
    size = MODELS["seedance-25-i2v"]["size"]
    assert size["max"] == 30 and sv.request_cost(size, {"duration": "30", "resolution": "720p"})[2] is None
    assert sv.request_cost(size, {"duration": "31", "resolution": "720p"})[2] == sv.ABOVE_MAX
    cost, _, _ = sv.request_cost(size, {"duration": "40", "resolution": "720p"}, limits=False)
    assert cost > MAX_APP_USD and sv.covering("seedance-25-i2v", MODELS["seedance-25-i2v"], cost) == []


# The phase-1 app names a rung of the new ladder keeps (same name, same job, same phase-1 max and rule). Every other
# phase-1 name is dropped: an sdk-service on main routes only to an advertised variant and otherwise to the base app
# (sdk-service/app.py `_size_variant_app` on main before #1641; `_size_route` since), so no job fails for it.
# LPA-819 v5 placement: kling-v3-turbo-i2v--5s, seedance-25-i2v--5s, sonilo-t2m--60s and veo-t2v--6s are no longer
# rungs (dropped, not renamed); the 5000c TTS and 16mp flux names are rungs again at their phase-1 job. The host-pay
# rule (2026-12-16) makes 14 more phase-1 names rungs again, each at its phase-1 job (a kept name must accept every job
# it is the cheapest covering app for: place_rungs renames by price one that would not, e.g. grok-imagine-lite-i2v).
KEPT_PHASE1 = {
    "eleven-v4-tts--5000c", "eleven-v4-turbo-tts--5000c", "flux-dev--16mp",
    "flux-schnell--16mp", "gemini-38-flash-tts--5000c",
    "kling-o3-i2v--5s", "kling-o3-i2v--8s", "kling-o3-i2v--15s", "kling-o3-ref2v--8s",
    "kling-o3-ref2v--15s", "kling-o3-t2v--5s", "kling-o3-t2v--15s",
    "kling-v3-turbo-i2v--8s", "kling-v3-turbo-i2v--15s",
    "sonilo-t2m--600s",  # seedance-mini-ref2v--8s and --15s: Seedance 2.0 Mini retired 2026-12-18
    # back once the 2026-12-17 catalog change (24 retired, 15 added) freed slots: the same job, so the same name
    "kling-o3-ref2v--5s", "kling-o3-t2v--8s", "seedance-25-i2v--10s", "veo-i2v--8s", "veo-transition--8s",
    # PixVerse C1 priced by resolution (2026-12-17): its phase-1 5 s job is a rung again; 8 s and 15 s are not.
    # Mirelo SFX 1.6 is retired (fal withdrew it), so its names go with it
    "pixverse-transition--5s",
}
# Phase-1 names that were 30-day overpay rungs and gave way to the rungs the host-pay rule needs at every character,
# frame, second and option (review, 2026-12-16). Dropped, never reused for another job.
DROPPED_FOR_RULE = {"seedance-25-i2v--20s"}


def test_the_phase1_app_names_kept_are_rungs_at_their_phase1_job():
    phase1 = json.loads((HERE / "inputs" / "phase1-variants.json").read_text())
    rows = {sv.variant_name(cap, v["label"]): (cap, v) for cap, vs in phase1["models"].items() for v in vs}
    now = {v["name"]: v for cap, e in MODELS.items() for v in sv.variants_of(cap, e)}
    assert set(rows) & set(now) == KEPT_PHASE1
    assert not DROPPED_FOR_RULE & set(now) and not DROPPED_FOR_RULE & KEPT_PHASE1
    for name in KEPT_PHASE1:
        cap, row = rows[name]
        size = MODELS[cap]["size"]
        assert now[name]["phase1_max"] == float(row["max"]), name
        assert size["phase1_rule"] == phase1["rules"][cap], name
        cost, _, reason = sv.request_cost(size, dict(row.get("tier") or {}), quantity=float(row["max"]))
        assert reason is None and now[name]["price"] == pytest.approx(br._price(cost), abs=1e-9), name
    for name, v in now.items():
        assert ("phase1_max" in v) == (name in KEPT_PHASE1), name
        if name not in KEPT_PHASE1:
            assert name not in rows, f"{name} reuses a dropped phase-1 name at another job"


def test_app_names_are_unique():
    names = [v["name"] for cap, e in MODELS.items() for v in sv.variants_of(cap, e)]
    assert len(names) == len(set(names)) and not set(names) & set(MODELS)


# --- the cost function ---------------------------------------------------------------------------------------


def test_count_rule_multiplies_the_per_image_cost_and_refuses_above_max_count():
    size = {"rule": {"kind": "count", "default_num_images": 1}, "cost": {"unit_usd": 0.04}, "max": 1,
            "max_count": 2, "defaults": {"num_images": 1}}
    assert sv.request_cost(size, {})[0] == pytest.approx(0.04)
    assert sv.request_cost(size, {"num_images": 2}, quantity=None)[2] == sv.ABOVE_MAX  # max quantity 1
    size["max"] = 2
    assert sv.request_cost(size, {"num_images": 2})[0] == pytest.approx(0.08)
    assert sv.request_cost(size, {"num_images": 3})[2] == sv.ABOVE_MAX
    assert sv.request_cost(size, {"num_images": "2"})[2] == sv.UNKNOWN


def test_fee_options_min_units_and_items_are_added():
    size = {"rule": {"kind": "duration", "param": "duration", "default": 5}, "max": 15,
            "cost": {"unit_usd": 0.1, "fee_usd": 0.5, "min_units": 3,
                     "options": [{"param": "hd", "when": True, "usd": 0.2}],
                     "per_item": {"param": "refs", "free": 1, "usd_each": 0.05, "max": 3}}}
    assert sv.request_cost(size, {"duration": 1})[0] == pytest.approx(0.3 + 0.5)
    assert sv.request_cost(size, {"duration": 5, "hd": True, "refs": ["a", "b", "c"]})[0] == pytest.approx(
        0.5 + 0.5 + 0.2 + 0.1)
    assert sv.request_cost(size, {"refs": ["a"] * 4})[2] == sv.ABOVE_MAX
    assert sv.request_cost(size, {"duration": 16})[2] == sv.ABOVE_MAX


def test_a_pinned_count_may_be_lower_but_not_higher():
    size = {"rule": {"kind": "fixed"}, "max": 1, "cost": {"unit_usd": 0.1, "pinned": {"num_samples": 2}}}
    assert sv.request_cost(size, {})[0] == pytest.approx(0.1)
    assert sv.request_cost(size, {"num_samples": 1})[2] is None
    # More samples than fal's price assumes: the size is unknown (routed to the top app, never refused).
    assert sv.request_cost(size, {"num_samples": 3})[2] == sv.UNKNOWN
    assert sv.request_cost(size, {"num_samples": "2"})[2] == sv.UNKNOWN


def test_an_input_rule_needs_its_measured_length_and_is_bounded_when_unmeasured():
    size = MODELS["lipsync"]["size"]
    args = {"video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"}
    assert sv.needs_measuring(size, args) == ["video_url", "audio_url"]
    assert sv.request_cost(size, args)[2] == sv.UNKNOWN
    # sync_mode cut_off (fal's default): fal's output, and bill, stop at the shorter input, plus a frame's margin
    # (LPA-819 fal-billing eval: 3.04 s video + 2.22 s audio billed 2.25 s); the other modes keep the longer
    cost, quantity, _ = sv.request_cost(size, args, measured={"video_url": 4.2, "audio_url": 7})
    assert quantity == pytest.approx(4.3) and cost == pytest.approx(4.3 * size["cost"]["unit_usd"])
    cost, quantity, _ = sv.request_cost(size, {**args, "sync_mode": "loop"}, measured={"video_url": 4.2, "audio_url": 7})
    assert quantity == pytest.approx(7.1) and cost == pytest.approx(7.1 * size["cost"]["unit_usd"])
    # both inputs at the longest we allow, read as measured ones are: the pad applies (review 2026-12-17)
    assert sv.bound_cost(size, args) == pytest.approx((size["max"] + 0.1) * size["cost"]["unit_usd"])


def test_a_seconds_rule_with_an_input_takes_the_longer():
    size = MODELS["sonilo-v2m"]["size"]
    args = {"video_url": "https://x/v.mp4", "duration": 10}
    # plus fal's output padding margin: 3%, at least 0.1 s (LPA-819 fal-billing eval: 5.042 s in, 5.143 s out)
    assert sv.request_cost(size, args, measured={"video_url": 30})[1] == pytest.approx(30.9)
    assert sv.request_cost(size, args, measured={"video_url": 3})[1] == pytest.approx(10.3)


def test_an_unknown_size_is_never_free():
    for cap, e in MODELS.items():
        size = e.get("size") or {}
        cost, _, reason = sv.request_cost(size, {"duration": "forever", "num_images": "x", "text": 5})
        assert (cost is None) == (reason is not None), cap
        assert cost is None or cost > 0, cap


@pytest.mark.parametrize("value", [math.inf, -1, 0, "abc", None])
def test_a_bad_quantity_is_unknown(value):
    size = MODELS["kling-o3-t2v"]["size"]
    if value is None:
        assert sv.request_cost(size, {"duration": value})[2] is None  # the default is injected
    else:
        assert sv.request_cost(size, {"duration": value})[2] == sv.UNKNOWN


# --- fewer apps: fit under livepeer/node's 256 runners per orchestrator (owner, 2026-12-11) ----------------------


def test_the_placement_fills_the_host_and_covers_every_offered_model():
    """LPA-819 v5: every offered, priced model is placed (build_rates.py refuses a rungs file that misses one); the
    host-pay rule's rungs (2026-12-16) come first, then place_rungs.py adds overpay rungs until the host registers
    960 apps (node >= v1.0.13: 1,024 apps per orchestrator, less the 0 other apps there and 64 headroom). The
    30-day overpay fell from main's $217.35 (3.5% of fal's bill) to $13.01 (0.21%) on a coarse rule grid; holding the
    rule for every character, frame (from fal's minimum), second and option (review, 2026-12-16) takes all but one of
    those overpay slots: $86.90 (1.4%), still well under main's."""
    # placed: the host's 960 less the 29 shared apps plus the RETIRED rungs the build drops (place_rungs.placement_budget)
    # placed: the host's 960 less the 29 shared apps plus the RETIRED rungs the build drops (place_rungs.placement_budget)
    assert RUNGS["_placement"]["apps_per_host"] == br.MAX_APPS_PER_HOST - len(br.shared_apps()) + len(br.RETIRED) == 950
    assert RATES["_policy"]["apps_per_host"] == br.MAX_APPS_PER_HOST == 960
    assert br.MAX_APPS_PER_HOST == br.NODE_MAX_APPS - br.NON_FAL_APPS_ON_ORCHESTRATOR - br.APP_HEADROOM
    assert set(RUNGS["models"]) == set(OFFERED)
    assert RUNGS["_placement"]["overpay_usd_30d"] < RUNGS["_placement"]["fal_usd_30d"] * 0.015


def test_the_30_day_commonest_jobs_route_to_a_rung_priced_at_them():
    """The audit's most frequent sizes get their own app (cheapest covering app = their own price), within the
    host-pay rule."""
    common = {"seedance-25-i2v": ({"duration": "4", "resolution": "720p"}, 1.860613),
              "kling-o3-i2v": ({"duration": "5"}, 0.56)}
    for cap, (args, price) in common.items():
        cost = sv.request_cost(MODELS[cap]["size"], args)[0]
        assert _cheapest_covering(cap, cost)[1] == pytest.approx(price), cap
        assert price <= br.rule_bound(cost), cap
