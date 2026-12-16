"""The host-pay rule (owner, LPA-819 v5, 2026-12-16): for every job size of an offered, size-priced model, the cheapest
app whose price covers the job is paid at most max(1.25 x its cost, its cost + $0.02).

place_rungs.py meets it for every model, with no left-over (it fails rather than build past MAX_APPS_PER_HOST).
These tests hold the shipped ladders (fal-app/models.json) to it, model by model and job size by job size."""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import place_rungs as pr  # noqa: E402
import size_variants as sv  # noqa: E402

RATES = json.loads((HERE / "rates.json").read_text())
MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
RUNGS = json.loads(br.RUNGS.read_text())
PRICED = RATES["models"]
OFFERED = br.offered_caps({"models": {c: {"capacity": MODELS[c].get("capacity")} for c in MODELS}}, PRICED)
RULED = [cap for cap in OFFERED if br.rule_applies(cap, PRICED[cap])]


def _ladder(cap: str) -> list[float]:
    return [price for _, price in sv.ladder(cap, MODELS[cap])]


def test_the_bound_is_125_percent_or_two_cents_more():
    assert (br.RULE_RATIO, br.RULE_SLACK_USD) == (1.25, 0.02)
    assert br.rule_bound(1.0) == pytest.approx(1.25)
    assert br.rule_bound(0.04) == pytest.approx(0.06)  # a small job: cost + $0.02 is the larger
    assert br.rule_bound(0.08) == pytest.approx(0.10)  # the two meet at $0.08


@pytest.mark.parametrize("cap", sorted(RULED))
def test_every_job_size_of_every_model_runs_within_the_rule(cap):
    misses = br.rule_misses(PRICED[cap], _ladder(cap))
    assert misses == [], (cap, [(round(c, 6), q, a, p) for c, q, a, p in misses[:5]])


def test_every_size_priced_offered_model_is_held_to_the_rule():
    """101 models: every offered model whose cost depends on the job size or its options, Nano Banana 3 aside; none
    is left over."""
    assert len(RULED) == RUNGS["_placement"]["rule"]["met"] == 101
    assert "left_over" not in RUNGS["_placement"]["rule"]
    for cap in ("kling-45-t2v", "kling-45-i2v", "happywan-t2v", "happywan-i2v", "happywan-edit", "happywan-extend",
                "happywan-ref2v", "seedance-25-i2v", "kling-o3-i2v", "minimax-music-3", "meshy-v7-i3d",
                "meshy-v7-mv3d"):
        assert cap in RULED, cap


def test_the_owner_examples_now_run_on_an_app_priced_at_them():
    """kling-45-t2v 480p 5 s ($0.245) ran on the $1.97 app; happywan-i2v 480p 3 s ($0.15) on the $1.00 app."""
    for cap, args, cost in (("kling-45-t2v", {"resolution": "480p", "duration": 5}, 0.245),
                            ("happywan-i2v", {"resolution": "480p", "duration": 3}, 0.15)):
        c = sv.request_cost(MODELS[cap]["size"], args)[0]
        assert c == pytest.approx(cost), cap
        assert sv.covering(cap, MODELS[cap], c)[0][1] <= br.rule_bound(c), cap


def test_nano_banana_3_is_exempt_and_keeps_its_base_app_alone():
    for cap in br.RULE_EXEMPT:
        assert cap not in RULED and MODELS[cap]["size"]["variants"] == [], cap


@pytest.mark.parametrize("cap", ["kling-45-t2v", "happywan-i2v", "seedance-25-i2v", "minimax-music-3"])
def test_the_rule_ladder_meets_the_rule_with_the_fewest_rungs(cap):
    """_rule_rungs: from the base and top apps, the fewest rungs that meet the rule (checked against a plain greedy,
    which is optimal for interval cover), each at a job's own price."""
    rec = PRICED[cap]
    base = RUNGS["models"][cap]["base"]["price"]
    top = br._price(br._biggest_job(rec)[0])
    fixed = sorted({base, top})
    rungs = pr._rule_rungs(rec, fixed)
    assert br.rule_misses(rec, fixed + list(rungs)) == []
    prices = sorted({br._price(c) for c, _, _ in br.rule_jobs(rec)})
    have, greedy = list(fixed), 0
    for c, _, _ in br.rule_jobs(rec):
        if not any(sv.covers(p, c) and p <= br.rule_bound(c) + 1e-9 for p in have):
            have.append(max(p for p in prices if p <= br.rule_bound(c) + 1e-9))
            greedy += 1
    assert len(rungs) == greedy
    for price, job in rungs.items():
        assert br._job_cost(rec, job) == price


def test_no_app_is_priced_above_one_payment():
    """MAX_APP_USD = $15: the signer pays up to $16 a call and node v1.0.13's ticket ceilings 0.015 ETH ($15 at ETH
    >= $1,000). An app priced above what one call carries is refused by every orchestrator."""
    assert br.MAX_APP_USD == 15.00
    for cap, e in MODELS.items():
        if "price" in e:
            assert e["price"] <= br.MAX_APP_USD + 1e-9, cap
        for v in (e.get("size") or {}).get("variants") or []:
            assert v["price"] <= br.MAX_APP_USD + 1e-9, (cap, v["label"], v["price"])
    for cap, rec in PRICED.items():  # and no allowed job costs more than one payment: it is above max
        assert br._biggest_job(rec)[0] <= br.MAX_APP_USD + sv.EPSILON, cap


def test_happywan_edit_480p_with_a_6_second_input_lands_on_a_480p_rung_near_its_cost():
    """The staging job that was strict-routed to the 1080p21s app: a 6.08 s input at 480p is 12.16 billed seconds
    (input plus output), $0.608; it runs on a 480p rung within the rule."""
    e = MODELS["happywan-edit"]
    cost, quantity, reason = sv.request_cost(e["size"], {"resolution": "480p", "video_url": "u"},
                                             measured={"video_url": 6.08})
    assert reason is None and quantity == pytest.approx(12.16) and cost == pytest.approx(0.608)
    name, price = sv.covering("happywan-edit", e, cost)[0]
    assert name.startswith("happywan-edit--480p") and price <= br.rule_bound(cost)


# Review 2026-12-16: the rule was held on a coarse grid (every 100 characters, every whole second of a frame model,
# every 5/10/60 s above a minute, no options or extra items), and 2,000+ real job sizes broke it. Each case below broke
# it on f760787; the brute-force walk that found them recomputes the cost from the cost block, not from rule_jobs.
@pytest.mark.parametrize("cap,args,measured", [
    ("chatterbox-tts", {"text": "x" * 1201}, None),          # paid $0.0525 for $0.030025
    ("gemini-tts", {"prompt": "x" * 401}, None),
    ("ltx-q-t2v", {"num_frames": 25}, None),                  # 25 frames (fal allows 9+): paid the 2 s app
    ("wan-22-t2v-lora", {"num_frames": 17}, None),            # fal's minimum
    ("wan-22-t2v-lora", {"num_frames": 18}, None),
    ("cosmos-3-i2v", {"num_frames": 25}, None),
    ("minimax-music-3", {"duration": 11}, None),              # between the 5 s grid points
    ("sonilo-t2m", {"duration": 21}, None),
    ("heygen-filler-removal", {"video_url": "u"}, {"video_url": 61}),
    ("veed-clean-audio", {"audio_url": "u"}, {"audio_url": 61}),
    ("meshy-v7-i3d", {"should_texture": False}, None),        # an option: $0.80 paid the $1.20 app
    ("meshy-v7-i3d", {"enable_animation": True}, None),
    ("meshy-v7-mv3d", {"should_texture": False}, None),
    ("minimax-h3-ref2v", {"resolution": "768P", "duration": 1, "reference_image_urls": ["x"] * 6}, None),
])
def test_a_job_between_the_old_grid_points_or_with_an_option_runs_within_the_rule(cap, args, measured):
    e = MODELS[cap]
    cost, _, reason = sv.request_cost(e["size"], sv.fal_arguments(e, args), measured=measured)
    assert reason is None, (cap, reason)
    assert sv.covering(cap, e, cost)[0][1] <= br.rule_bound(cost) + 1e-9, (cap, cost, sv.covering(cap, e, cost)[0])


@pytest.mark.parametrize("cap", sorted(c for c in RULED if PRICED[c]["rule"]["kind"] == "characters"))
def test_every_character_count_of_a_tts_model_runs_within_the_rule(cap):
    e = MODELS[cap]
    param = PRICED[cap]["rule"]["param"]
    for n in range(1, int(PRICED[cap]["max"] * 1000) + 1):
        cost = sv.request_cost(e["size"], {param: "x" * n})[0]
        assert sv.covering(cap, e, cost)[0][1] <= br.rule_bound(cost) + 1e-9, (cap, n)


def test_frames_are_checked_from_fals_minimum_and_ltx_15s_is_covered():
    assert PRICED["ltx-q-t2v"]["min_frames"] == 9 and PRICED["wan-22-t2v-lora"]["min_frames"] == 17
    e = MODELS["ltx-q-t2v"]
    cost, q, reason = sv.request_cost(e["size"], {"num_frames": 361})
    assert reason is None and q == pytest.approx(361 / 24)
    assert sv.covering("ltx-q-t2v", e, cost)[0][1] <= br.rule_bound(cost) + 1e-9
