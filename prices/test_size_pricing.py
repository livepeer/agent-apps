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

# No app is priced above this: the most one call can carry (the signer's $16, the tickets' 0.015 ETH on node v1.0.13).
MAX_APP_USD = 15.00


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


def test_variant_prices_rise_differ_from_the_base_and_stay_under_the_payment_ceiling():
    """Variants are listed cheapest first. The base app keeps its price (owner, 2026-12-16), so a host-pay rung may
    sit below it (sdk-service and fal-app route on the sorted ladder, size_variants.ladder); never at it."""
    for cap, e in SIZED.items():
        if e["size"].get("exception"):
            continue
        prices = [v["price"] for v in e["size"].get("variants") or []]
        assert prices == sorted(prices), cap
        assert len(set(prices + [e["price"]])) == len(prices) + 1, cap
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


def test_frames_use_the_callers_frame_rate_both_ways():
    """Owner D4 (2026-12-17): fal bills num_frames / the rate it renders at, the caller's when sent (a higher rate is
    a shorter, cheaper job; a lower one a longer, dearer job); absent, the priced (fal's default) rate."""
    rule = {"kind": "frames", "param": "num_frames", "default": 121, "fps": 24}
    assert sv.request_quantity(rule, {"num_frames": 240, "frames_per_second": 60}) == 4
    assert sv.request_quantity(rule, {"num_frames": 240, "frames_per_second": 12}) == 20
    assert sv.request_quantity(rule, {"num_frames": 240, "frames_per_second": 24.0}) == 10
    assert sv.request_quantity(rule, {}) == pytest.approx(121 / 24)
    for bad in (0, -1, "fast", True):
        assert sv.request_quantity(rule, {"num_frames": 240, "frames_per_second": bad}) is None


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
    """No regression (owner, 2026-12-11): every base app keeps main's price, the catalogue's per-call price, except
    where LPA-819 v5 changed it: a catalogue price that is a cost rounded down is rounded up to the micro-dollar, and
    an offered model's base is its cheapest placed rung (inputs/rungs-v5.json, 30 days of jobs), or for a model with
    no traffic its default request when main's price does not cover that."""
    main = json.loads((HERE / "inputs" / "catalogue-prices.json").read_text())["prices"]
    rates = json.loads((HERE / "rates.json").read_text())["models"]
    for cap, e in MODELS.items():
        if cap not in main:
            continue
        base = (rates.get(cap) or {}).get("base") or {}
        if "catalogue_price" in base:
            assert base["catalogue_price"] == main[cap]["per_call_usd"] and e["price"] > main[cap]["per_call_usd"], cap
            # "its job's cost under fal's current price": a model re-priced by tier (PixVerse C1, Ray 3.2 i2v,
            # 2026-12-17) keeps its base job, at fal's price for it now
            placed = base["rule"].startswith(("30-day placement", "no traffic", "the biggest allowed job",
                                               "the default request", "its job's cost under fal's current price"))
            assert placed or e["price"] - main[cap]["per_call_usd"] <= 1.0001e-6, cap
        else:
            assert e["price"] == main[cap]["per_call_usd"], cap


def test_an_omitted_absent_tier_is_priced():
    """qwen-image-3-edit with no image_size: fal sizes to the input, priced at the custom-size rate ($0.075, fal's 2K
    price), so it never runs on an app below $0.075 (never under pay a host): LPA-819 v5 prices its base app there."""
    e = MODELS["qwen-image-3-edit"]
    cost, quantity, reason = sv.request_cost(e["size"], {})
    assert reason is None and cost == pytest.approx(0.075, abs=1e-3)
    assert sv.covering("qwen-image-3-edit", e, cost)[0] == ("qwen-image-3-edit", 0.075)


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
def test_qwen_image_3_has_a_2k_app_at_fals_2k_price(cap):
    """t2i: the $0.04 base and a 2k rung. edit: its default request is priced at 2K, so its base app is $0.075
    (LPA-819 v5 placement); the host-pay rule (2026-12-16) gives its 1K presets a $0.04 rung below it."""
    want = {"qwen-image-3-t2i": [(cap, 0.04), (f"{cap}--2k", 0.075)],
            "qwen-image-3-edit": [(f"{cap}--squarehd1x", 0.04), (cap, 0.075)]}[cap]
    assert sv.ladder(cap, MODELS[cap]) == want


@pytest.mark.parametrize("cap", QWEN)
@pytest.mark.parametrize("preset", ["square_hd", "square", "portrait_4_3", "portrait_16_9", "landscape_4_3",
                                    "landscape_16_9"])
def test_qwen_image_3_1k_presets_run_on_the_04_cent_app(cap, preset):
    """t2i: its base app; edit: its 1K rung (the host-pay rule). Either way the host is paid fal's $0.04."""
    cost, name, price = _routed(cap, {"image_size": preset})
    assert name == sv.ladder(cap, MODELS[cap])[0][0] and price == 0.04 and cost == pytest.approx(0.04)


@pytest.mark.parametrize("cap", QWEN)
def test_qwen_image_3_a_custom_size_runs_on_its_2k_app(cap):
    for size in ({"width": 1024, "height": 768}, {"width": 2048, "height": 2048}, {"width": 512, "height": 512}):
        cost, name, price = _routed(cap, {"image_size": size})
        assert price == 0.075 and name == sv.ladder(cap, MODELS[cap])[-1][0] and cost == pytest.approx(0.075)


def test_qwen_image_3_edit_with_no_size_runs_on_its_2k_priced_base_app():
    cost, name, price = _routed("qwen-image-3-edit", {})
    assert (name, price) == ("qwen-image-3-edit", 0.075) and cost == pytest.approx(0.075)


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
                if source + out > size["max"]:
                    continue
                if source + out > sv.tier_limit(size, args):  # a job above the model's max is not offered
                    assert sv.request_cost(size, args, measured={"video_url": source})[2] == sv.ABOVE_MAX
                    continue
                cost, q, why = sv.request_cost(size, args, measured={"video_url": source})
                assert why is None and q == source + out, (cap, res, source, out)
                assert cost == pytest.approx(rate * (source + out))  # fal: output + source, at the output tier
                app = _cheapest_cover(cap, cost)
                if cost <= MAX_APP_USD + sv.EPSILON:
                    assert app is not None and sv.covers(app[1], cost), (cap, res, source, out)
                else:
                    assert app is None  # above every app: refused, never run below cost


def test_a_sum_rule_without_the_measured_source_is_unknown_and_bounded_at_the_max():
    size = MODELS["happywan-extend"]["size"]
    args = {"prompt": "p", "video_url": "v", "resolution": "480p", "duration": 5}
    assert sv.request_cost(size, args)[2] == sv.UNKNOWN
    assert sv.needs_measuring(size, args) == ["video_url"]
    assert sv.bound_cost(size, args) == pytest.approx(0.05 * 35)  # the longest source (30 s) plus the 5 s asked
    edit = MODELS["happywan-edit"]["size"]
    assert sv.request_quantity(edit["rule"], {"video_url": "v"}, {"video_url": 7}) == 14  # output follows the source


@pytest.mark.parametrize("cap", ["happywan-ref2v", "happywan-t2v", "happywan-i2v", "happywan-prime-t2v",
                                 "happywan-prime-i2v", "happywan-prime-ref2v", "pixverse-v7-t2v", "pixverse-v7-i2v",
                                 "pixverse-v7-ref2v"])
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


# Offered at 1K only (owner 2026-12-16). The cost is an upper bound on fal's token bill (LPA-819 fal-billing eval,
# 2026-12-17: the flat measured $0.0416 was BELOW fal's bill on the edit): the prompt's bytes + 64 and 1,120 tokens per
# input image at $1.764/M, the 1K output image's 1,120 tokens at $35.294/M and 1,000 text/thinking tokens at $8.823/M.
# Each base app covers the bound at the largest request allowed; 2K, 4K and 8K are not rated.
NANO_BANANA_3_BASE = {"nano-banana-3": 0.07669, "nano-banana-3-edit": 0.104349}


@pytest.mark.parametrize("cap", sorted(NANO_BANANA_3_BASE))
def test_nano_banana_3_is_offered_at_1k_at_the_measured_cost_and_refuses_the_rest(cap):
    """1K only, charged at the bound on fal's bill; the base app (host pay) covers the largest; 2K+ are refused."""
    entry = MODELS[cap]
    assert "offered" not in entry
    assert sv.ladder(cap, entry) == [(cap, NANO_BANANA_3_BASE[cap])]
    assert entry["size"]["defaults"]["resolution"] == "1K"
    cost, _, why = sv.request_cost(entry["size"], {"prompt": "p", "resolution": "1K"})
    out = (1120 * 35.294 + 1000 * 8.823) / 1e6
    assert why is None and cost == pytest.approx((64 + 1) * 1.764 / 1e6 + out)
    assert sv.covers(NANO_BANANA_3_BASE[cap], entry["size"]["max"])
    assert sv.request_cost(entry["size"], {"prompt": "p"})[0] == pytest.approx(cost)  # default tier 1K
    assert sv.request_cost(entry["size"], {"prompt": "p" * 101})[0] == pytest.approx(cost + 100 * 1.764 / 1e6)
    for res in ("2K", "4K", "8K"):
        assert sv.request_cost(entry["size"], {"prompt": "p", "resolution": res})[2] == sv.UNPRICED, res
    assert sv.request_cost(entry["size"], {"prompt": "p", "resolution": "1K", "num_images": 2})[2] == sv.ABOVE_MAX
