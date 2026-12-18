"""The cost function is fal's real bill (LPA-819 fal-billing eval, 2026-12-17).

The eval ran 15 jobs on staging and read fal's own bill for each (lpa850/release/fal-billing/eval/before/results.md).
Each case below is one of those jobs, with the input lengths sdk-service measured, and fal's bill: our cost is never
below it (rule 2) and, where fal's rule is known exactly, equal to it. fal's rules are from each model's page (read
2026-12-17); build_rates.py records each source.

Run:  python -m pytest prices/test_fal_billing.py -q
"""
import json
import math
import pathlib

import pytest

import build_rates as br
import size_variants as sv

HERE = pathlib.Path(__file__).resolve().parent
MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
OFFER_END = br.HAPPYWAN_OFFER["until_unix"]
# the last admission at the offer rate, and the first at the list rate: a job is priced at the rate it may be billed
# at when it ends, up to OFFER_END_HORIZON_S after admission (review 2026-12-17)
DURING, AFTER = OFFER_END - sv.OFFER_END_HORIZON_S - 1, OFFER_END - sv.OFFER_END_HORIZON_S


def _cost(cap, args, measured=None, now=None):
    cost, quantity, reason = sv.request_cost(MODELS[cap]["size"], args, measured, limits=False, now=now)
    assert reason is None, (cap, reason)
    return cost, quantity


# (job, capability, arguments, measured input seconds, fal's bill, exact: our cost equals it)
EVAL = [
    ("J01", "happywan-edit", {"video_url": "u", "resolution": "480p"}, {"video_url": 3.042}, 0.152083, True),
    ("J02", "happywan-extend", {"video_url": "u", "resolution": "480p", "duration": 2}, {"video_url": 3.042},
     0.126042, True),
    ("J03", "bria-video-bg-remove", {"video_url": "u"}, {"video_url": 3.042}, 0.152083, True),
    ("J04", "lipsync", {"video_url": "v", "audio_url": "a"}, {"video_url": 3.042, "audio_url": 2.22}, 0.30, False),
    ("J05", "sync-lipsync-v3", {"image_url": "i", "audio_url": "a"}, {"audio_url": 2.22}, 0.293333, False),
    ("J06", "talking-head", {"image_url": "i", "audio_url": "a", "resolution": "720p"}, {"audio_url": 2.22},
     0.3648, False),
    ("J07", "sonilo-v2m", {"video_url": "v"}, {"video_url": 5.042}, 0.046289, False),
    ("J08", "mirelo-sfx", {"text_prompt": "steps", "duration": 2.5}, None, 0.05, True),
    ("J09", "ltx-q-t2v", {"num_frames": 49, "frames_per_second": 30, "resolution": "landscape_16_9"}, None,
     29 * 0.0024075, True),
    ("J10", "nano-banana-3", {"prompt": "A small red fox in snowy woods, soft morning light.", "resolution": "1K"},
     None, 0.041694, False),
    ("J11", "nano-banana-3-edit", {"prompt": "Add a soft shadow.", "image_urls": ["u"], "resolution": "1K"}, None,
     0.043596, False),
    ("J12", "ray-32-reframe", {"video_url": "v", "resolution": "540p", "aspect_ratio": "1:1", "duration": "5s"},
     {"video_url": 3.042}, 0.24, True),
    ("J13", "flux-schnell", {"image_size": "landscape_4_3"}, None, 0.003, True),
    ("J14", "kling-45-t2v", {"resolution": "480p", "duration": 5}, None, 0.245, True),
    ("J15", "seedance-25-t2v", {"resolution": "480p", "duration": "4"}, None, 0.822402, False),
]


@pytest.mark.parametrize("job,cap,args,measured,fal,exact", EVAL, ids=[e[0] for e in EVAL])
def test_every_eval_job_costs_at_least_fals_bill(job, cap, args, measured, fal, exact):
    cost, _ = _cost(cap, args, measured, now=DURING)  # the eval ran during fal's HappyWan offer
    assert cost >= fal - 5e-6, (job, cost, fal)
    if exact:
        # the probe reads 3.042 s where fal counts 73/24 = 3.0417 s: a few micro-dollars above
        assert cost == pytest.approx(fal, abs=1e-4), (job, cost)
    else:
        assert cost <= 1.2 * fal, (job, cost, fal)  # a stated margin, never a multiple
    # and an app covers it within the rule (the shared ladder, LPA-819 d2)
    assert sv.rule_bound(cost) >= min(p for p in br.shared_grid() if sv.covers(p, cost))


# --- 1. HappyWan: fal's 50% offer until 2027-01-14 00:00 UTC, then the list rate, by itself ---------------------------


@pytest.mark.parametrize("cap", [c for c in br.HAPPYWAN if not c.startswith("happywan-prime-")])
def test_happywan_bills_the_offer_rate_until_its_end_and_the_list_rate_from_then(cap):
    args = {"resolution": "720p", "duration": 5, "video_url": "u", "prompt": "p"}
    measured = {"video_url": 4.0}
    list_cost, q = _cost(cap, args, measured, now=AFTER)
    offer_cost, q2 = _cost(cap, args, measured, now=DURING)
    assert q == q2 and offer_cost == pytest.approx(list_cost / 2)
    assert list_cost == pytest.approx(0.10 * q)  # $0.10/s at 720p (fal's page)
    for res, rate in (("480p", 0.05), ("720p", 0.10), ("1080p", 0.20)):
        assert _cost(cap, {**args, "resolution": res}, measured, now=AFTER)[0] == pytest.approx(rate * q)
        assert _cost(cap, {**args, "resolution": res}, measured, now=DURING)[0] == pytest.approx(rate / 2 * q)
    # the switch reads the current time unless pinned: CLOCK (the build pins the list rate)
    with sv.clock_at(DURING):
        assert _cost(cap, args, measured)[0] == pytest.approx(offer_cost)
    assert MODELS[cap]["size"]["cost"]["offer"]["until"] == "2027-01-14T00:00:00Z"


def test_the_apps_are_priced_at_the_list_rate_and_meet_the_rule_on_both_sides_of_the_offer():
    """Apps keep their list prices (a build does not depend on the day it runs); build_rates.check_rule holds every
    HappyWan job to the rule during the offer too, where the shared ladder takes the halved costs."""
    e = MODELS["happywan-t2v"]
    names = dict(sv.ladder("happywan-t2v", e))
    assert names["happywan-t2v"] == 1.0  # the base app: 1080p 5 s at the list rate
    rates = json.loads((HERE / "rates.json").read_text())
    recs = {c: rates["models"][c] for c in br.HAPPYWAN}
    for cap, rec in recs.items():
        own = [float(rec["base"]["price"])] + [br._job_cost(rec, a) for a in rec["apps"]]
        with sv.clock_at(DURING):
            assert br.rule_breaks(cap, rec, own + br.shared_grid()) == [], cap



@pytest.mark.parametrize("cap", [c for c in br.HAPPYWAN if c.startswith("happywan-prime-")])
def test_happywan_prime_bills_half_its_list_rate_until_the_offer_ends(cap):
    # fal's page (2026-12-17): "Before discounts, each second of output costs $0.068 at 480p, $0.14 at 720p, $0.28 at
    # 1080p, $0.51 at 4K"; "Get 50% off this endpoint until January 14, 2027 at 00:00 UTC".
    args = {"duration": 5, "prompt": "p", "hdr": False}
    for res, rate in (("480p", 0.068), ("720p", 0.14), ("1080p", 0.28), ("4k", 0.51)):
        after, q = _cost(cap, {**args, "resolution": res}, {}, now=AFTER)
        during, q2 = _cost(cap, {**args, "resolution": res}, {}, now=DURING)
        assert q == q2 == 5
        assert after == pytest.approx(rate * 5) and during == pytest.approx(rate * 5 / 2)

# --- 2. lip sync: fal bills its output, which cut_off ends at the shorter input --------------------------------------


@pytest.mark.parametrize("mode,quantity", [(None, 2.32), ("cut_off", 2.32), ("loop", 3.142), ("bounce", 3.142),
                                           ("silence", 3.142), ("remap", 3.142)])
def test_lipsync_bills_the_shorter_input_on_cut_off_and_the_longer_otherwise(mode, quantity):
    args = {"video_url": "v", "audio_url": "a", **({"sync_mode": mode} if mode else {})}
    cost, q = _cost("lipsync", args, {"video_url": 3.042, "audio_url": 2.22})
    assert q == pytest.approx(quantity) and cost == pytest.approx(quantity * 8 / 60)  # $8 a minute
    assert MODELS["lipsync"]["size"]["defaults"]["sync_mode"] == "cut_off"  # fal's default, sent explicitly


# --- 3. output a little longer than its input: a stated margin ------------------------------------------------------


@pytest.mark.parametrize("cap,args,seconds,billed", [
    ("talking-head", {"image_url": "i", "audio_url": "a"}, 2.22, 2.47),     # fal: 2.28 s out
    ("sync-lipsync-v3", {"image_url": "i", "audio_url": "a"}, 2.22, 2.32),  # fal: 2.20 s out
    ("sonilo-v2m", {"video_url": "v"}, 5.042, 5.042 * 1.03),                # fal: 5.143 s out (2.0% more)
    ("sonilo-v2m", {"video_url": "v"}, 1.5, 1.6),                           # at least 0.1 s
])
def test_an_output_billed_model_adds_a_margin_above_its_input(cap, args, seconds, billed):
    name = "audio_url" if "audio_url" in args else "video_url"
    _, q = _cost(cap, args, {name: seconds})
    assert q == pytest.approx(billed)


# --- 4. ltx: megapixels of video, width x height x frames, rounded up ------------------------------------------------


@pytest.mark.parametrize("resolution,dims", [("landscape_16_9", (1024, 576)), ("square_hd", (1024, 1024)),
                                             ("square", (512, 512)), ({"width": 1280, "height": 720}, (1280, 720))])
@pytest.mark.parametrize("frames,fps", [(121, 24), (49, 30), (9, 60), (361, 12)])
def test_ltx_bills_megapixel_frames_at_any_frame_rate(resolution, dims, frames, fps):
    args = {"num_frames": frames, "frames_per_second": fps, "resolution": resolution}
    want = math.ceil(dims[0] * dims[1] * frames / 1e6 - 1e-9) * 0.0024075
    assert _cost("ltx-q-t2v", args)[0] == pytest.approx(want, abs=1e-9)


def test_ltx_auto_is_priced_at_1080p_and_an_audio_length_counts_its_frames_at_the_callers_rate():
    cost, _ = _cost("ltx-q-i2v", {"image_url": "i", "num_frames": 121})  # resolution auto (fal's default)
    assert cost == pytest.approx(math.ceil(1920 * 1080 * 121 / 1e6) * 0.0024075)
    # ltx-q-a2v follows its audio: 5 s at 30 fps is 150 frames
    cost, _ = _cost("ltx-q-a2v", {"audio_url": "a", "num_frames": 9, "frames_per_second": 30,
                                  "resolution": "square"}, {"audio_url": 5.0})
    assert cost == pytest.approx(math.ceil(512 * 512 * 150 / 1e6) * 0.0024075)


# --- 5. ray reframe: per STARTED source second ------------------------------------------------------------------------


@pytest.mark.parametrize("source,billed", [(3.042, 4), (4.0, 4), (4.001, 5), (9.5, 10)])
@pytest.mark.parametrize("duration", ["5s", "10s"])
def test_ray_reframe_bills_started_source_seconds_not_the_duration(source, billed, duration):
    for res, rate in (("540p", 0.06), ("720p", 0.12), ("1080p", 0.36)):
        cost, q = _cost("ray-32-reframe", {"video_url": "v", "resolution": res, "duration": duration},
                        {"video_url": source})
        assert q == billed and cost == pytest.approx(rate * billed)


# --- 4b. cosmos: whole seconds ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("frames,fps,billed", [(189, 24, 8), (24, 24, 1), (25, 24, 2), (5, 24, 1)])
def test_cosmos_bills_whole_seconds(frames, fps, billed):
    cost, q = _cost("cosmos-3-i2v", {"image_url": "i", "num_frames": frames, "frames_per_second": fps})
    assert q == billed and cost == pytest.approx(0.05 * billed)


# --- 6. seedance: tokens of the real output size ---------------------------------------------------------------------


@pytest.mark.parametrize("cap", br.SEEDANCE)
def test_seedance_bills_tokens_of_the_output_size_per_aspect_ratio(cap):
    usd = {"480p": 0.0214, "720p": 0.0214} if cap.startswith("seedance-25-") else {"720p": 0.0226}  # 2.6: no 480p
    for res, sizes in br.SEEDANCE_SIZES.items():
        if res not in usd:
            assert sv.request_cost(MODELS[cap]["size"], {"resolution": res})[2] == sv.UNPRICED, (cap, res)
            continue
        for ar, (w, h) in sizes.items():
            cost, _ = _cost(cap, {"resolution": res, "aspect_ratio": ar, "duration": "8"})
            assert cost == pytest.approx(w * h * 8 * 24 / 1024 * usd[res] / 1000, rel=1e-9), (cap, res, ar)
        auto, _ = _cost(cap, {"resolution": res, "duration": "8"})  # aspect_ratio auto: the largest output
        assert auto == pytest.approx(max(w * h for w, h in sizes.values()) * 8 * 24 / 1024 * usd[res] / 1000)
    for res in ("1080p", "4k"):  # no output size published: refused
        assert sv.request_cost(MODELS[cap]["size"], {"resolution": res})[2] == sv.UNPRICED


# --- 7. nano-banana-3: a bound on the token bill -----------------------------------------------------------------------


def test_nano_banana_bounds_the_token_bill_and_grows_with_the_prompt_and_input_images():
    size = MODELS["nano-banana-3-edit"]["size"]
    base = sv.request_cost(size, {"prompt": "p"})[0]
    assert sv.request_cost(size, {"prompt": "p", "image_urls": ["a", "b", "c"]})[0] == pytest.approx(
        base + 3 * 1120 * 1.764e-6)
    assert sv.request_cost(size, {"prompt": "é" * 10})[0] == pytest.approx(base + 19 * 1.764e-6)  # 20 bytes
    assert size["rule"]["out_text_tokens"] == 1000 and size["rule"]["out_image_tokens"]["tokens"] == {"1K": 1120}


# --- 8. flux megapixels: per image, rounded up (unchanged) -----------------------------------------------------------


def test_flux_schnell_still_rounds_each_image_up_to_a_megapixel():
    assert sv.ROUND_UP_MEGAPIXELS is True
    assert _cost("flux-schnell", {"image_size": "landscape_4_3"})[0] == pytest.approx(0.003)
    assert _cost("flux-schnell", {"image_size": {"width": 1100, "height": 1000}})[0] == pytest.approx(0.006)


# --- review 2026-12-17 ------------------------------------------------------------------------------------------------


def _input_models():
    for cap, e in sorted(MODELS.items()):
        size = e.get("size") or {}
        rule = size.get("rule") or {}
        if e.get("capacity") != 0 and not size.get("exception") and (rule.get("inputs") or rule.get("output_follows")):
            yield cap


@pytest.mark.parametrize("cap", list(_input_models()))
def test_the_bound_of_an_unmeasured_input_covers_every_length_we_allow(cap):
    """bound_cost reads the inputs at their longest as measured ones are read (pad, round, combine, the caller's frame
    rate): it was the cost at quantity = max, below the cost of a job at that length (ltx-q-a2v at 60 fps, $1.80 for
    $4.49; talking-head, lipsync, sync-lipsync-v3 and sonilo at their max, a little below)."""
    size = MODELS[cap]["size"]
    rule = size["rule"]
    names = list(rule.get("inputs") or []) + ([rule["output_follows"]] if rule.get("output_follows") else [])
    tier = (size.get("cost") or {}).get("tier") or {}
    tiers = [{tier["param"]: v} for v in tier.get("rates") or {}] or [{}]
    rates = [{}] + ([{"frames_per_second": f} for f in (8, 30, sv.FPS_MAX)] if rule.get("fps") else [])
    modes = [{}] + ([{"sync_mode": m} for m in ("cut_off", "loop")] if rule.get("combine") else [])
    for extra in (dict(t, **r, **m) for t in tiers for r in rates for m in modes):
        args = {**{n: "u" for n in names}, **extra}
        bound = sv.bound_cost(size, args, now=AFTER)
        limit = sv.tier_limit(size, sv.inject_defaults(size, args))
        if bound is None or limit is None:
            continue
        for length in (0.5, limit / 3, limit - 0.04, limit):
            for name in names:
                measured = {n: (length if n == name else limit) for n in names}
                cost, _, why = sv.request_cost(size, args, measured, limits=False, now=AFTER)
                if why is None:
                    assert cost <= bound + 1e-9, (cap, extra, measured, cost, bound)


@pytest.mark.parametrize("cap,name,length", [("ray-32-reframe", "video_url", 30.0), ("talking-head", "audio_url", 61.0),
                                             ("lipsync", "audio_url", 61.0), ("sonilo-v2m", "video_url", 121.0)])
def test_an_input_longer_than_we_allow_is_refused_even_without_limits(cap, name, length):
    size = MODELS[cap]["size"]
    names = list(size["rule"].get("inputs") or [])
    args = {n: "u" for n in names}
    measured = {n: 1.0 for n in names}
    for limits in (True, False):
        assert sv.request_cost(size, args, {**measured, name: length}, limits=limits)[2] == sv.ABOVE_MAX, limits
    assert sv.request_cost(size, args, {**measured, name: sv.tier_limit(size, sv.inject_defaults(size, args))},
                           limits=False)[2] is None


def test_the_offer_is_read_an_hour_ahead_so_a_job_billed_after_its_end_is_priced_at_the_list_rate():
    """A job admitted at the offer rate may end, and be billed, after the offer ends: within OFFER_END_HORIZON_S of
    the end it is priced at the list rate. The default clock (CLOCK unset: the current time) reads the same way."""
    assert sv.OFFER_END_HORIZON_S >= 1800
    size = MODELS["happywan-t2v"]["size"]
    args = {"resolution": "720p", "duration": 5}
    end = br.HAPPYWAN_OFFER["until_unix"]
    assert sv.request_cost(size, args, now=end - sv.OFFER_END_HORIZON_S - 1)[0] == pytest.approx(0.25)
    for t in (end - sv.OFFER_END_HORIZON_S, end - 60, end - 1, end):
        assert sv.request_cost(size, args, now=t)[0] == pytest.approx(0.5), t


def test_the_offer_follows_the_wall_clock_when_nothing_pins_it(monkeypatch):
    import types

    end = br.HAPPYWAN_OFFER["until_unix"]
    monkeypatch.setattr(sv, "CLOCK", None)
    size, args = MODELS["happywan-t2v"]["size"], {"resolution": "720p", "duration": 5}
    for t, want in ((end - 2 * sv.OFFER_END_HORIZON_S, 0.25), (end - 600, 0.5), (end + 1, 0.5)):
        monkeypatch.setattr(sv, "time", types.SimpleNamespace(time=lambda t=t: t))
        assert sv.request_cost(size, args)[0] == pytest.approx(want), t


@pytest.mark.parametrize("cap,args", [
    ("cosmos-3-i2v", {"image_url": "i", "num_frames": 189}),
    ("wan-22-t2v-lora", {"num_frames": 81}),
    ("ltx-q-t2v", {"num_frames": 121, "resolution": "square"}),
])
def test_a_frame_rate_above_fals_largest_is_refused(cap, args):
    size = MODELS[cap]["size"]
    assert sv.request_cost(size, {**args, "frames_per_second": sv.FPS_MAX})[2] in (None, sv.ABOVE_MAX)
    for fps in (61, 120, 1000):
        for limits in (True, False):
            assert sv.request_cost(size, {**args, "frames_per_second": fps}, limits=limits)[2] == sv.NOT_ACCEPTED
        assert sv.fps_refusal(size["rule"], {**args, "frames_per_second": fps}) == sv.NOT_ACCEPTED
    assert sv.fps_refusal(size["rule"], args) is None


def test_nano_banana_edit_counts_a_mask_as_an_input_image():
    size = MODELS["nano-banana-3-edit"]["size"]
    one = sv.request_cost(size, {"prompt": "p", "image_urls": ["a"]})[0]
    assert sv.request_cost(size, {"prompt": "p", "image_urls": ["a"], "mask_url": "m"})[0] == pytest.approx(
        one + 1120 * 1.764e-6)
