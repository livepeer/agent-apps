"""Size pricing (LPA-819 phase 2): the size blocks in fal-app/models.json, the sizing rules and the cost function.

size_variants.py here is the one copy of the cost function: fal-app's image copies it and sdk-service is built
with it from the agent-apps release it is pinned to (LPA-850). The runner's own size check is tested in
fal-app/test_size_variants.py (this file was test_size_variants.py in simple-infra).

Run:  python -m pytest prices -q
"""
import json
import pathlib
import re
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import size_variants as sv  # noqa: E402

MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
SIZED = {cap: e for cap, e in MODELS.items() if "size" in e}

# No app is priced above this: one call carries at most 100 tickets (about $4.32), LPA-819 D2 (a).
MAX_APP_USD = 4.25


# --- size blocks in models.json --------------------------------------------------------------------------------


def test_every_size_block_is_well_formed():
    assert SIZED, "models.json declares no size pricing"
    for cap, e in SIZED.items():
        size = e["size"]
        if size.get("exception"):
            assert set(size) == {"exception"}, cap
            continue
        assert size["rule"]["kind"] in sv.RULE_KINDS, cap
        assert "unit_usd" in size["cost"] or "tier" in size["cost"], cap
        assert size["max"] > 0 and "base_max" in size, cap
        labels = [v["label"] for v in size["variants"]]
        assert len(set(labels)) == len(labels), cap
        assert all(re.fullmatch(r"[a-z0-9]+", label) for label in labels), cap


def test_variant_prices_rise_start_above_the_base_and_stay_under_the_payment_ceiling():
    for cap, e in SIZED.items():
        if e["size"].get("exception"):
            continue
        prices = [v["price"] for v in e["size"].get("variants") or []]
        assert prices == sorted(prices), cap
        assert all(p > e["price"] for p in prices), cap
        assert all(p <= MAX_APP_USD for p in prices + [e["price"]]), cap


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


def test_a_dearer_tier_costs_more_and_an_unpriced_tier_has_no_price():
    size = SIZED["veo-t2v"]["size"]
    c720, _, _ = sv.request_cost(size, {"duration": "8s", "resolution": "720p"})
    c720b, _, _ = sv.request_cost(size, {"duration": "8s", "resolution": "720P"})  # case does not matter
    c4k, _, _ = sv.request_cost(size, {"duration": "8s", "resolution": "4k"})
    assert c720 == c720b and c4k > c720
    assert sv.request_cost(size, {"duration": "8s", "resolution": "8k"}) == (None, None, sv.UNPRICED)


# --- the ladder against main's phase-1 names and prices --------------------------------------------------------

def test_the_vendored_phase1_check_is_mains_file_byte_for_byte():
    """size_phase1.py is origin/main d1925030's fal-app size_variants.py, unchanged: it IS the runner check a
    not-yet-refreshed fal-app runs, and the rule old sdk-services route by."""
    import hashlib

    for path in (HERE / "size_phase1.py",):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == "955dc227e2a02dc2a018f03cc2036e28429fae07fdb1f3ce82ad3d3e6d16af3b", path


def test_no_job_skips_its_cheapest_covering_app_because_it_is_a_phase1_name():
    """sdk-service skips a phase-1 app name for a job main's phase-1 check refuses (size phase1 skip), so a kept
    phase-1 name must accept every job whose cheapest covering app it is, else the job overpays on the next rung
    (veo-i2v 4k 4 s at $2.40 once skipped the 1080p-only `--6s` for `--4k6s` at $3.60: ~$73 per 30 days)."""
    import phase1_payloads

    rates = json.loads((HERE / "rates.json").read_text())["models"]
    checked = 0
    for cap, e in SIZED.items():
        size = e["size"]
        if "phase1_rule" not in size:
            continue
        tier = (size.get("cost") or {}).get("tier") or {}
        for payload in phase1_payloads.payloads(size, list(tier.get("rates") or {})):
            raw = sv.fal_arguments(e, payload)
            cost, quantity, reason = sv.request_cost(size, sv.inject_defaults(size, raw), limits=False)
            allowed = rates[cap].get("quantities")
            if reason is not None or (allowed and quantity not in allowed):
                continue  # fal itself refuses a duration outside its enum
            covering = sv.covering(cap, e, cost)
            if not covering or covering[0][0] == cap:
                continue
            first = next(v for v in sv.variants_of(cap, e) if v["name"] == covering[0][0])
            checked += 1
            assert sv.phase1_accepts(size, first, raw), (cap, first["name"], payload, cost)
    assert checked > 100, checked


def test_every_base_price_is_mains():
    """No regression (owner, 2026-12-11): every base app keeps main's price, the catalogue's per-call price."""
    main = json.loads((HERE / "inputs" / "catalogue-prices.json").read_text())["prices"]
    for cap, e in MODELS.items():
        if cap in main:
            assert e["price"] == main[cap]["per_call_usd"], cap


def test_an_omitted_absent_tier_is_priced():
    """qwen-image-3-edit with no image_size: fal sizes to the input, priced at the custom-size rate ($0.075, fal's 2K
    price), so it runs on the 2k rung, never on the $0.04 base app (never under pay a host)."""
    e = MODELS["qwen-image-3-edit"]
    cost, quantity, reason = sv.request_cost(e["size"], {})
    assert reason is None and cost == pytest.approx(0.075, abs=1e-3)
    assert sv.covering("qwen-image-3-edit", e, cost)[0] == ("qwen-image-3-edit--2k", 0.075)


QWEN = {"qwen-image-3-t2i": {}, "qwen-image-3-edit": {"image_urls": ["https://x/a.png"]}}


def _routed(cap: str, params: dict) -> tuple[float, str, float]:
    """(fal cost, the cheapest app that covers it, that app's price) for a request, as sdk-service routes it."""
    e = MODELS[cap]
    args = sv.inject_defaults(e["size"], sv.fal_arguments(e, {**QWEN[cap], **params}))
    cost, _, reason = sv.request_cost(e["size"], args, limits=False)
    assert reason is None, (cap, params, reason)
    name, price = sv.covering(cap, e, cost)[0]
    assert price >= cost - sv.EPSILON  # never under pay the host
    return cost, name, price


@pytest.mark.parametrize("cap", QWEN)
def test_qwen_image_3_has_a_2k_rung_at_fals_2k_price(cap):
    assert MODELS[cap]["price"] == 0.04
    assert [(v["name"], v["price"]) for v in sv.variants_of(cap, MODELS[cap])] == [(f"{cap}--2k", 0.075)]


@pytest.mark.parametrize("cap", QWEN)
@pytest.mark.parametrize("preset", ["square_hd", "square", "portrait_4_3", "portrait_16_9", "landscape_4_3",
                                    "landscape_16_9"])
def test_qwen_image_3_1k_presets_stay_on_the_base_app(cap, preset):
    cost, name, price = _routed(cap, {"image_size": preset})
    assert name == cap and cost == pytest.approx(0.04)


@pytest.mark.parametrize("cap", QWEN)
def test_qwen_image_3_a_custom_size_runs_on_the_2k_rung(cap):
    for size in ({"width": 1024, "height": 768}, {"width": 2048, "height": 2048}, {"width": 512, "height": 512}):
        cost, name, price = _routed(cap, {"image_size": size})
        assert (name, price) == (f"{cap}--2k", 0.075) and cost == pytest.approx(0.075)


def test_qwen_image_3_edit_with_no_size_runs_on_the_2k_rung():
    cost, name, price = _routed("qwen-image-3-edit", {})
    assert (name, price) == ("qwen-image-3-edit--2k", 0.075) and cost == pytest.approx(0.075)


def test_qwen_image_3_t2i_with_no_size_is_fals_default_1k_on_the_base_app():
    """fal's default image_size for text-to-image is square_hd (1K): $0.04, the base app."""
    cost, name, price = _routed("qwen-image-3-t2i", {})
    assert (name, price) == ("qwen-image-3-t2i", 0.04) and cost == pytest.approx(0.04)


@pytest.mark.parametrize("cap", QWEN)
def test_qwen_image_3_no_job_costs_more_than_the_app_it_routes_to(cap):
    sizes = [None, {}, *[{"image_size": p} for p in MODELS[cap]["size"]["cost"]["tier"]["rates"]],
             {"image_size": {"width": 640, "height": 480}}]
    for params in sizes:
        cost, name, price = _routed(cap, params or {})
        assert cost <= price + sv.EPSILON


# --- LPA-855 M4: new caps never under pay a host (cost <= the routed app's price at every job) ------------------

HAPPYWAN_RATES = {"480p": 0.05, "720p": 0.10, "1080p": 0.20}  # fal list, per billed second


def _cheapest_cover(cap, cost):
    apps = sv.covering(cap, MODELS[cap], cost)
    return apps[0] if apps else None


@pytest.mark.parametrize("cap", ["happywan-edit", "happywan-extend"])
def test_happywan_edit_and_extend_bill_the_source_plus_the_output(cap):
    size = MODELS[cap]["size"]
    assert size["rule"]["kind"] == "sum" and size["max"] == 30
    for res, rate in HAPPYWAN_RATES.items():
        for source in range(2, 16):  # every source up to the 15 s the max allows (30 billed seconds)
            for out in ([source] if cap == "happywan-edit" else range(2, 16)):
                args = {"prompt": "p", "video_url": "v", "resolution": res}
                if cap == "happywan-extend":
                    args["duration"] = out
                cost, q, why = sv.request_cost(size, args, measured={"video_url": source})
                if source + out > size["tier_max"].get(res, size["max"]):
                    assert why == sv.ABOVE_MAX, (cap, res, source, out)  # 1080p above 21 s: refused before any charge
                    continue
                assert why is None and q == source + out, (cap, res, source, out)
                assert cost == pytest.approx(rate * (source + out))  # fal: output + source, at the output tier
                app = _cheapest_cover(cap, cost)
                if cost <= MAX_APP_USD:
                    assert app is not None and sv.covers(app[1], cost), (cap, res, source, out)
                else:
                    assert app is None  # above every app: refused, never run below cost


def test_a_sum_rule_without_the_measured_source_is_unknown_and_bounded_at_the_max():
    size = MODELS["happywan-extend"]["size"]
    args = {"prompt": "p", "video_url": "v", "resolution": "480p", "duration": 5}
    assert sv.request_cost(size, args)[2] == sv.UNKNOWN
    assert sv.needs_measuring(size, args) == ["video_url"]
    assert sv.bound_cost(size, args) == pytest.approx(0.05 * 30)
    edit = MODELS["happywan-edit"]["size"]
    assert sv.request_quantity(edit["rule"], {"video_url": "v"}, {"video_url": 7}) == 14  # output follows the source


@pytest.mark.parametrize("cap", ["happywan-ref2v", "kling-45-t2v", "kling-45-i2v", "happywan-t2v", "happywan-i2v"])
def test_new_duration_caps_are_covered_at_every_tier_and_length(cap):
    size = MODELS[cap]["size"]
    for res, rate in size["cost"]["tier"]["rates"].items():
        for d in range(2, int(size["max"]) + 1):
            cost, _, why = sv.request_cost(size, {"prompt": "p", "resolution": res, "duration": d})
            if why is not None:
                continue
            assert cost == pytest.approx(rate * d)
            app = _cheapest_cover(cap, cost)
            assert app is not None or cost > MAX_APP_USD, (cap, res, d)


NANO_BANANA_3 = {"nano-banana-3": {"1K": 0.065, "2K": 0.084, "4K": 0.159, "8K": 0.425},
                 "nano-banana-3-edit": {"1K": 0.077, "2K": 0.097, "4K": 0.171, "8K": 0.438}}


@pytest.mark.parametrize("cap", sorted(NANO_BANANA_3))
def test_nano_banana_3_has_one_app_per_resolution_at_the_provisional_price(cap):
    entry = MODELS[cap]
    assert [p for _, p in sv.ladder(cap, entry)] == list(NANO_BANANA_3[cap].values())
    assert [n for n, _ in sv.ladder(cap, entry)] == [cap, f"{cap}--2k", f"{cap}--4k", f"{cap}--8k"]
    for res, price in NANO_BANANA_3[cap].items():
        cost, _, why = sv.request_cost(entry["size"], {"prompt": "p", "resolution": res})
        assert why is None and cost == pytest.approx(price)
        assert sv.request_cost(entry["size"], {"prompt": "p", "resolution": res, "num_images": 2})[2] == sv.ABOVE_MAX


# Owner 2026-12-16 (agent-apps #17): an input whose length sets fal's bill is capped at the top rung, so a longer one is
# refused before any charge (sdk-service measures it and refuses size_above_max) instead of running on the top app.
INPUT_LENGTH_CAPS = {
    "lipsync": ({"audio_url": "a", "video_url": "v"}, "audio_url", 31),
    "talking-head": ({"audio_url": "a", "image_url": "i"}, "audio_url", 26),
    "h3-max-recast": ({"video_url": "v", "resolution": "768P"}, "video_url", 14),
}


@pytest.mark.parametrize("cap", sorted(INPUT_LENGTH_CAPS))
def test_input_length_is_capped_at_the_top_rung(cap):
    args, param, top = INPUT_LENGTH_CAPS[cap]
    size = MODELS[cap]["size"]
    assert size["max"] == top
    top_price = max(p for _, p in sv.ladder(cap, MODELS[cap]))
    others = {name: 1.0 for name in size["rule"]["inputs"]}  # every input the rule names must be measured
    cost, quantity, why = sv.request_cost(size, args, measured={**others, param: top})
    assert why is None and quantity == top and cost == pytest.approx(top_price)
    assert sv.request_cost(size, args, measured={**others, param: top + 0.5})[2] == sv.ABOVE_MAX


# --- Owner decision B on #17 (2026-12-16): the new caps are STRICT and cover every job the Agent sends -------------

SDK = json.loads((HERE / "size_variants.json").read_text())["models"]  # the table sdk-service reads
STRICT_CAPS = {"happywan-edit", "happywan-extend", "happywan-i2v", "happywan-ref2v", "happywan-t2v", "kling-45-i2v",
               "kling-45-t2v", "nano-banana-3", "nano-banana-3-edit"}
# The worst price/cost the ladder may charge over every job the Agent sends (3-15 s shots; edit/extend 6-30 billed s).
RATIO = {"happywan-t2v": 1.5, "happywan-i2v": 1.5, "happywan-ref2v": 1.5, "happywan-edit": 1.5,
         "happywan-extend": 1.5, "kling-45-t2v": 2.0, "kling-45-i2v": 2.0}
# The largest billed seconds a HappyWan edit/extend job may have at each resolution (1080p: the $4.20 top rung).
SUM_TOP = {"480p": 30, "720p": 30, "1080p": 21}


def test_exactly_the_nine_new_caps_are_strict():
    assert {c for c, e in SDK.items() if e["size"].get("strict") is True} == STRICT_CAPS
    assert all("strict" not in e["size"] or e["size"]["strict"] is True for e in SDK.values())
    for cap in STRICT_CAPS:
        assert MODELS[cap]["size"]["strict"] is True  # fal-app reads the same block


def _agent_jobs(cap):
    """Every job the Agent can send to `cap`, as (resolution, args, measured, billed quantity)."""
    size = SDK[cap]["size"]
    tiers = size["cost"]["tier"]["rates"]
    for res in tiers:
        if cap.startswith("nano-banana-3"):
            yield res, {"prompt": "p", "resolution": res, "num_images": 1}, None, 1.0
        elif cap == "happywan-edit":
            for billed in range(6, SUM_TOP[res] + 1):  # source s, output s: billed 2s
                yield res, {"prompt": "p", "video_url": "v", "resolution": res}, {"video_url": billed / 2}, billed
        elif cap == "happywan-extend":
            for source in range(3, 16):
                for segment in range(3, 16):
                    if source + segment <= SUM_TOP[res]:
                        yield (res, {"prompt": "p", "video_url": "v", "resolution": res, "duration": segment},
                               {"video_url": source}, source + segment)
        else:
            for d in range(3, 16):
                yield res, {"prompt": "p", "resolution": res, "duration": d}, None, d


@pytest.mark.parametrize("cap", sorted(STRICT_CAPS))
def test_s40_every_agent_job_routes_to_a_covering_app_within_the_ratio(cap):
    """Scorecard row S40: the Agent's largest job at every resolution (15 s; edit/extend 30 billed s, 21 at 1080p;
    Nano Banana 3 one image at every resolution, 8K included) is priced without a refusal and routed to an app whose
    price covers its cost; over every job it can send, price/cost stays within the ratio (1.5 HappyWan, 2.0 Kling)."""
    entry = SDK[cap]
    worst, top = 0.0, {}
    for res, args, measured, billed in _agent_jobs(cap):
        cost, q, why = sv.request_cost(entry["size"], args, measured=measured)
        assert why is None and q == pytest.approx(billed), (cap, res, billed, why)
        apps = sv.covering(cap, entry, cost)
        assert apps and apps[0][1] + sv.EPSILON >= cost, (cap, res, billed, cost)
        worst = max(worst, apps[0][1] / cost)
        top[res] = max(top.get(res, 0.0), billed)
    if cap in RATIO:
        assert worst <= RATIO[cap] + 1e-9, (cap, worst)
        want = SUM_TOP if cap in ("happywan-edit", "happywan-extend") else {r: 15 for r in top}
        assert top == want  # the maximum job at every resolution was checked
    else:
        assert set(top) == {"1K", "2K", "4K", "8K"}


@pytest.mark.parametrize("cap", sorted(RATIO))
def test_s40_a_job_above_the_agents_max_is_refused_before_any_charge(cap):
    entry = SDK[cap]
    if cap in ("happywan-edit", "happywan-extend"):
        for res, top in SUM_TOP.items():
            args = {"prompt": "p", "video_url": "v", "resolution": res}
            if cap == "happywan-extend":
                args["duration"] = 15
                measured = {"video_url": top - 15 + 1}
            else:
                measured = {"video_url": (top + 1) / 2}
            assert sv.request_cost(entry["size"], args, measured=measured)[2] == sv.ABOVE_MAX, (cap, res)
    else:
        for res in entry["size"]["cost"]["tier"]["rates"]:
            args = {"prompt": "p", "resolution": res, "duration": 16}
            assert sv.request_cost(entry["size"], args)[2] == sv.ABOVE_MAX, (cap, res)


def test_a_tier_max_bounds_the_unmeasured_sum_at_its_tier():
    size = SDK["happywan-edit"]["size"]
    assert size["tier_max"] == {"1080p": 21} and size["max"] == 30
    for res, top in SUM_TOP.items():
        args = {"prompt": "p", "video_url": "v", "resolution": res}
        assert sv.bound_cost(size, args) == pytest.approx(HAPPYWAN_RATES[res] * top)
    assert sv.bound_cost(size, {"prompt": "p", "video_url": "v"}) == pytest.approx(4.2)  # fal's default is 1080p
    assert max(p for _, p in sv.ladder("happywan-edit", SDK["happywan-edit"])) == pytest.approx(4.2)


def test_tier_max_matches_tier_values_case_blind_and_ignores_others():
    size = {"rule": {"kind": "duration", "param": "duration"}, "max": 30, "tier_max": {"1080P": 10},
            "cost": {"tier": {"param": "resolution", "rates": {"720p": 0.1, "1080p": 0.2}}}, "defaults": {}}
    assert sv.request_cost(size, {"duration": 11, "resolution": "1080p"})[2] == sv.ABOVE_MAX
    assert sv.request_cost(size, {"duration": 10, "resolution": "1080p"})[2] is None
    assert sv.request_cost(size, {"duration": 30, "resolution": "720p"})[2] is None
    assert sv.request_cost(size, {"duration": 11, "resolution": "1080p"}, limits=False)[2] is None


def test_sync_carries_strict_and_tier_max_into_the_size_block():
    import sync_prices

    rec = {"rule": {"kind": "duration", "param": "duration"}, "cost": {"unit_usd": 0.1}, "defaults": {}, "max": 15,
           "tier_max": {"x": 3}, "strict": True, "base": {"price": 0.1}, "apps": []}
    _, size = sync_prices.size_block(rec)
    assert size["strict"] is True and size["tier_max"] == {"x": 3}
    _, plain = sync_prices.size_block({k: v for k, v in rec.items() if k not in ("strict", "tier_max")})
    assert "strict" not in plain and "tier_max" not in plain


def test_the_new_duration_caps_publish_fals_minimum_and_the_15_s_maximum():
    schemas = json.loads((HERE / "schemas.json").read_text())["caps"]
    for cap, low in {"happywan-t2v": 2, "happywan-i2v": 2, "happywan-ref2v": 2, "happywan-extend": 2,
                     "kling-45-t2v": 3, "kling-45-i2v": 3}.items():
        duration = schemas[cap]["input_schema"]["properties"]["duration"]
        assert (duration["minimum"], duration["maximum"]) == (low, 15), cap
    assert schemas["happywan-extend"]["size"]["max"] == 30  # billed seconds: source + segment
    assert schemas["happywan-edit"]["size"]["tier_max"] == {"1080p": 21}
    assert all(schemas[c]["size"]["strict"] is True for c in STRICT_CAPS)
