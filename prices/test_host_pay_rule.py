"""The host-pay rule (owner, LPA-819 v5, 2026-12-16; no exceptions since 2026-12-17): for every job size of an
offered, size-priced model, fractional sizes included, the cheapest app whose price covers the job is paid at most
max(1.25 x its cost, its cost + $0.02) (rule 1), and some app covers it (rule 2).

The apps a job may run on are the model's own (fal-app/models.json) and the shared price-step apps (LPA-819 design
d2: storyboard/falpay-c<cents>, size_variants.json "shared"). These tests hold the shipped tables to the rule, model
by model and job size by job size, on whole sizes (place_rungs.py's grid) and on a fine fractional sweep
(ladder-scripts/verify.py: every 0.01 unit and every 0.1% step, plus just above every app's price)."""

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

RATES = br.load_rates()
MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
RUNGS = json.loads(br.RUNGS.read_text())
PRICED = RATES["models"]
OFFERED = br.offered_caps({"models": {c: {"capacity": MODELS[c].get("capacity")} for c in MODELS}}, PRICED)
RULED = [cap for cap in OFFERED if br.rule_applies(cap, PRICED[cap])]
SIZES = json.loads((HERE / "size_variants.json").read_text())
SHARED = [price for _, price in sv.shared_ladder(SIZES)]


def _ladder(cap: str) -> list[float]:
    """Every price a job of `cap` may be paid: its own apps and, for an offered model, the shared apps."""
    return [price for _, price in sv.ladder(cap, MODELS[cap])] + (SHARED if cap in sv.shared_models(SIZES) else [])


def _cheapest(cap: str, cost: float) -> float:
    return sv.covering_candidates(cap, MODELS[cap], cost, doc=SIZES)[0][1]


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
    """95 models: every offered model whose cost depends on the job size or its options; none is left over, and the
    placement gives each its rule rungs (Nano Banana 3's 1K rungs are retired as unreachable: the shared apps cover it)."""
    assert RUNGS["_placement"]["rule"]["met"] == 95
    assert len(RULED) == 95 and {"nano-banana-3", "nano-banana-3-edit"} <= set(RULED)
    assert "left_over" not in RUNGS["_placement"]["rule"]
    for cap in ("happywan-prime-t2v", "pixverse-v7-t2v", "muse-video-2-v2v", "pixverse-i2v", "pixverse-transition", "seed3d-3-i3d",
                "happywan-t2v", "happywan-i2v", "happywan-edit", "happywan-extend",
                "happywan-ref2v", "seedance-25-i2v", "kling-o3-i2v", "minimax-music-3", "meshy-v7-i3d"):
        assert cap in RULED, cap


def test_the_owner_examples_now_run_on_an_app_priced_at_them():
    """happywan-i2v 480p 3 s ($0.15) ran on the $1.00 app (kling-45-t2v, the other example, is retired)."""
    for cap, args, cost in (("happywan-i2v", {"resolution": "480p", "duration": 3}, 0.15),):
        c = sv.request_cost(MODELS[cap]["size"], args)[0]
        assert c == pytest.approx(cost), cap
        assert _cheapest(cap, c) <= br.rule_bound(c), cap


def test_nano_banana_3_has_no_exemption_and_runs_on_a_shared_app_within_the_rule():
    """No exception (owner 2026-12-17). The cost is an upper bound on fal's token bill (LPA-819 fal-billing eval: the
    flat $0.0416 was 0.998x and 0.954x of fal's bill): the input text and images, the 1K output image (1,120 tokens)
    and 1,000 text/thinking tokens. The staging jobs (fal $0.041694 and $0.043596) bound at $0.0486 / $0.0505 and
    run on the shared $0.06 app, within the rule."""
    assert not hasattr(br, "RULE_EXEMPT")
    for cap, payload, fal in (
            ("nano-banana-3", {"prompt": "A small red fox in snowy woods, soft morning light."}, 0.041694),
            ("nano-banana-3-edit", {"prompt": "Add a soft shadow.", "image_urls": ["u"]}, 0.043596)):
        assert cap in sv.shared_models(SIZES), cap
        cost = sv.request_cost(MODELS[cap]["size"], payload)[0]
        assert fal < cost < 1.2 * fal
        assert sv.covering_candidates(cap, MODELS[cap], cost, doc=SIZES)[0] == ("storyboard/falpay-c6", 0.06)
        # the base app covers the bound at the largest request allowed
        assert sv.covers(MODELS[cap]["price"], MODELS[cap]["size"]["max"])
    edit = MODELS["nano-banana-3-edit"]["size"]
    one, two = (sv.request_cost(edit, {"prompt": "p", "image_urls": ["u"] * n})[0] for n in (1, 2))
    assert two - one == pytest.approx(1120 * 1.764e-6)  # each input image: 1,120 tokens at the input rate
    assert sv.request_cost(edit, {"prompt": "p", "image_urls": ["u"] * 15})[2] == sv.UNKNOWN  # above 14 images
    assert sv.request_cost(edit, {"prompt": "p", "resolution": "2K"})[2] == sv.UNPRICED


@pytest.mark.parametrize("cap", ["happywan-prime-t2v", "happywan-i2v", "seedance-25-i2v", "minimax-music-3"])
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
    assert max(SHARED) == br.MAX_APP_USD
    for cap, rec in PRICED.items():  # and no allowed job costs more than one payment: it is above max
        assert br._biggest_job(rec)[0] <= br.MAX_APP_USD + sv.EPSILON, cap


def test_happywan_edit_480p_with_a_6_second_input_runs_near_its_cost():
    """The staging job that was strict-routed to the 1080p21s app: a 6.08 s input at 480p is 12.16 billed seconds
    (input plus output), $0.608; it runs on a 480p rung within the rule."""
    e = MODELS["happywan-edit"]
    cost, quantity, reason = sv.request_cost(e["size"], {"resolution": "480p", "video_url": "u"},
                                             measured={"video_url": 6.08})
    assert reason is None and quantity == pytest.approx(12.16) and cost == pytest.approx(0.608)
    # its own 480p 15 s rung ($0.75) is within the rule; the shared $0.63 app is cheaper (LPA-819 d2)
    assert sv.covering_candidates("happywan-edit", e, cost, doc=SIZES) == [
        ("storyboard/falpay-c63", 0.63), ("storyboard/fal-happywan-edit--480p15s", 0.75)]
    # during fal's 50% offer (until 2027-01-14 00:00 UTC) the same job costs $0.304 and runs on the $0.31 app
    offer = br.HAPPYWAN_OFFER["until_unix"] - sv.OFFER_END_HORIZON_S  # the last hour is priced at the list rate
    cost = sv.request_cost(e["size"], {"resolution": "480p", "video_url": "u"}, measured={"video_url": 6.08},
                           now=offer - 1)[0]
    assert cost == pytest.approx(0.304)
    assert sv.covering_candidates("happywan-edit", e, cost, doc=SIZES)[0] == ("storyboard/falpay-c33", 0.33)
    assert sv.request_cost(e["size"], {"resolution": "480p", "video_url": "u"}, measured={"video_url": 6.08},
                           now=offer)[0] == pytest.approx(0.608)  # the list rate from then, by itself


# Review 2026-12-16: the rule was held on a coarse grid (every 100 characters, every whole second of a frame model,
# every 5/10/60 s above a minute, no options or extra items), and 2,000+ real job sizes broke it. Each case below broke
# it on f760787; the brute-force walk that found them recomputes the cost from the cost block, not from rule_jobs.
@pytest.mark.parametrize("cap,args,measured", [
    ("chatterbox-tts", {"text": "x" * 1201}, None),          # paid $0.0525 for $0.030025
    ("gemini-tts", {"prompt": "x" * 401}, None),
    ("ltx-q-t2v", {"num_frames": 25}, None),                  # 25 frames (fal allows 9+): paid the 2 s app
    ("wan-22-t2v-lora", {"num_frames": 17}, None),            # fal's minimum
    ("wan-22-t2v-lora", {"num_frames": 18}, None),
    ("minimax-music-3", {"duration": 11}, None),              # between the 5 s grid points
    ("sonilo-t2m", {"duration": 21}, None),
    ("heygen-filler-removal", {"video_url": "u"}, {"video_url": 61}),
    ("veed-clean-audio", {"audio_url": "u"}, {"audio_url": 61}),
    ("meshy-v7-i3d", {"should_texture": False}, None),        # an option: $0.80 paid the $1.20 app
    ("meshy-v7-i3d", {"enable_animation": True}, None),
    # fal's shortest length is 5 s (FAL_DURATION, refused below as fal_min since 2026-12-17)
    ("minimax-h3-ref2v", {"resolution": "768P", "duration": 5, "reference_image_urls": ["x"] * 6}, None),
])
def test_a_job_between_the_old_grid_points_or_with_an_option_runs_within_the_rule(cap, args, measured):
    e = MODELS[cap]
    cost, _, reason = sv.request_cost(e["size"], sv.fal_arguments(e, args), measured=measured)
    assert reason is None, (cap, reason)
    assert _cheapest(cap, cost) <= br.rule_bound(cost) + 1e-9, (cap, cost)


@pytest.mark.parametrize("cap", sorted(c for c in RULED if PRICED[c]["rule"]["kind"] == "characters"))
def test_every_character_count_of_a_tts_model_runs_within_the_rule(cap):
    e = MODELS[cap]
    param = PRICED[cap]["rule"]["param"]
    for n in range(1, int(PRICED[cap]["max"] * 1000) + 1):
        cost = sv.request_cost(e["size"], {param: "x" * n})[0]
        assert _cheapest(cap, cost) <= br.rule_bound(cost) + 1e-9, (cap, n)


def test_frames_are_checked_from_fals_minimum_and_ltx_15s_is_covered():
    assert PRICED["ltx-q-t2v"]["min_frames"] == 9 and PRICED["wan-22-t2v-lora"]["min_frames"] == 17
    e = MODELS["ltx-q-t2v"]
    cost, q, reason = sv.request_cost(e["size"], {"num_frames": 361})
    assert reason is None and q == pytest.approx(361 / 24)
    assert _cheapest("ltx-q-t2v", cost) <= br.rule_bound(cost) + 1e-9


# --- the shared price-step backstop (LPA-819 design d2, owner 2026-12-17) ---------------------------------------------

DESIGN_GRID = [0.02, 0.04, 0.06, 0.08, 0.10, 0.12, 0.15, 0.18, 0.22, 0.27, 0.33, 0.41, 0.51, 0.63, 0.78, 0.97, 1.21,
               1.51, 1.88, 2.35, 2.93, 3.66, 4.57, 5.71, 7.13, 8.91, 11.13, 13.91, 15.00]


def test_the_shared_ladder_is_the_cent_grid_of_the_design():
    """29 apps, $0.02 to $15, each the floor to the cent of max(1.25 p, p + $0.02); named by price in cents."""
    assert br.shared_grid() == pytest.approx(DESIGN_GRID)
    assert SHARED == pytest.approx(DESIGN_GRID)
    names = [name for name, _ in sv.shared_ladder(SIZES)]
    assert names[0] == "storyboard/falpay-c2" and names[-1] == "storyboard/falpay-c1500" and len(set(names)) == 29
    assert all(sv.is_shared_app(n) and not n.startswith(sv.FAL_APP_PREFIX) for n in names)
    for a, b in zip(DESIGN_GRID, DESIGN_GRID[1:]):
        assert b <= max(1.25 * a, a + 0.02) + 1e-9 and b > a


def test_the_shared_ladder_alone_meets_rule_1_for_any_cost_up_to_15_dollars():
    """Every cost in (0, $15] at $0.001 steps, and just above every price: the cheapest shared app covers it within
    the bound."""
    costs = [n / 1000 for n in range(1, 15001)] + [p + 1e-7 for p in SHARED[:-1]] + [1e-9, 15.0]
    for c in costs:
        covering = [p for p in SHARED if sv.covers(p, c)]
        assert covering and covering[0] <= sv.rule_bound(c) + 1e-9, c
    assert not [p for p in SHARED if sv.covers(p, 15.0 + 1e-6)]  # above one payment: no app (refused by max)


def test_the_app_count_is_at_most_960_with_the_29_shared_apps_and_the_retired_rungs():
    """A host registers at most 960 apps: the 29 shared apps, and every placed rung but those build_rates.RETIRED drops
    (LPA-819 d2). place_rungs.placement_budget() lets it place 960 - 29 + len(RETIRED), which fills the host
    (2026-12-17; it may stop short when no further rung cuts the 30-day overpay)."""
    assert br.MAX_APPS_PER_HOST == 960 and RATES["_policy"]["apps_per_host"] == 960
    assert len(br.RETIRED) == len(set(br.RETIRED)) == 19 and len(br.RETIRED_UNREACHABLE) == 2
    assert RUNGS["_placement"]["apps_per_host"] == 950 == pr.placement_budget() == 960 - 29 + 19
    assert sorted(RATES["_policy"]["retired"]) == sorted(br.RETIRED)
    registered = {sv.variant_name(cap, v["label"]) for cap, e in MODELS.items()
                  for v in (e.get("size") or {}).get("variants") or []}
    assert not registered & set(br.RETIRED)
    active = [c for c, e in MODELS.items() if e.get("capacity") != 0]
    assert len(active) + sum(len((MODELS[c].get("size") or {}).get("variants") or []) for c in active) + 29 == 960


@pytest.mark.parametrize("source", ["release", "previous"])
def test_new_price_labels_respect_existing_jobs_and_survive_a_rerun(source):
    cap = "ltx-q-i2v"
    models, recs = {"models": {cap: MODELS[cap]}}, {cap: PRICED[cap]}
    release = PRICED if source == "release" else {}
    previous = RUNGS["models"] if source == "previous" else {}
    placed, _ = pr.place(models, recs, [], release, {}, previous)
    labels = {v["label"] for v in placed[cap]["variants"]}
    # The no-traffic placement prices a different job at 12 cents. The original c12 belongs to a square HD job.
    assert "c12r2" in labels and "c12" not in labels
    assert "c7" in labels
    assert pr.place(models, recs, [], release, {}, placed)[0] == placed


def test_removed_placement_variant_is_retired_and_cannot_be_reassigned():
    cap = "ltx-q-i2v"
    previous = {cap: {"variants": [{"label": "c7"}]}}
    retired = pr.retired_variants(previous, {}, set())
    assert retired == {sv.variant_name(cap, "c7")}

    models, recs = {"models": {cap: MODELS[cap]}}, {cap: PRICED[cap]}
    placed, _ = pr.place(models, recs, [], {}, {}, {}, retired)
    labels = {v["label"] for v in placed[cap]["variants"]}
    assert "c7r2" in labels and "c7" not in labels
    assert pr.retired_variants({}, placed, retired) == retired
    assert '"_retired_variants": ["ltx-q-i2v--c7"]' in pr.render({
        "_what": "test", "_placement": {}, "_retired_variants": sorted(retired), "models": placed,
    })


def test_price_labels_skip_retired_and_already_allocated_names_for_this_model_only():
    assert pr._price_label("ltx-q-a2v", 0.04, {"c4r2"}) == "c4r3"
    assert pr._price_label("other", 0.04, set()) == "c4"


def test_unsafe_phase1_name_uses_the_same_price_label_rules(monkeypatch):
    cap = "grok-imagine-lite-i2v"
    models, recs = {"models": {cap: MODELS[cap]}}, {cap: PRICED[cap]}
    frozen = json.loads(br.PHASE1.read_text())
    phase1 = {cap: frozen["models"][cap], "_rules": frozen["rules"]}
    monkeypatch.setattr(br, "RETIRED", (*br.RETIRED, f"{cap}--c10"))
    placed, _ = pr.place(models, recs, [], {}, phase1, {})
    variant = next(v for v in placed[cap]["variants"] if v["price"] == 0.10)
    assert variant["label"] == "c10r2" and "phase1_max" not in variant
    assert pr.place(models, recs, [], {}, phase1, placed)[0] == placed


def test_every_offered_model_may_run_on_the_shared_apps():
    assert sorted(sv.shared_models(SIZES)) == sorted(OFFERED)
    assert SIZES["shared"]["capability_field"] == sv.SHARED_CAPABILITY_FIELD == "capability"
    assert json.loads((HERE.parent / "fal-app" / "models.json").read_text())["shared"] == SIZES["shared"]


def test_covering_candidates_filters_both_rules_and_puts_own_apps_first_on_a_tie():
    entry = {"price": 0.05, "size": {"variants": [{"label": "a", "price": 0.06}, {"label": "b", "price": 1.0}]}}
    doc = {"shared": {"app_prefix": "storyboard/", "apps": [{"name": "falpay-c6", "price": 0.06},
                                                            {"name": "falpay-c8", "price": 0.08}], "models": ["m"]}}
    got = sv.covering_candidates("m", entry, 0.055, doc=doc)
    assert got == [("storyboard/fal-m--a", 0.06), ("storyboard/falpay-c6", 0.06)]  # 0.05 < cost; 1.0 above bound
    assert sv.covering_candidates("m", entry, 0.065, doc=doc) == [("storyboard/falpay-c8", 0.08)]
    assert sv.covering_candidates("other", entry, 0.055, doc=doc) == [("storyboard/fal-other--a", 0.06)]  # no shared
    assert sv.covering_candidates("m", entry, None, doc=doc) == []
    assert sv.covering_candidates("m", entry, float("nan"), doc=doc) == []
    assert sv.covering_candidates("m", entry, 2.0, doc=doc) == []  # above every price: refused
    own = [("x/own", 0.07)]
    assert sv.covering_candidates("m", entry, 0.065, own_apps=own, doc=doc) == [("x/own", 0.07),
                                                                                 ("storyboard/falpay-c8", 0.08)]
    assert sv.rule_bound(0.04) == pytest.approx(0.06) and sv.rule_bound(1.0) == pytest.approx(1.25)
    assert sv.within_rule(0.06, 0.04) and not sv.within_rule(0.0399, 0.04) and not sv.within_rule(0.0601, 0.04)


def test_the_build_check_finds_breaks_without_the_shared_apps_and_none_with_them():
    """check_rule (the build's continuous check) is exact: without the shared ladder it finds the models whose own
    apps leave fractional sizes overpaid (ladder-design.md section 4); with it, none."""
    models = {"models": {c: {"capacity": MODELS[c].get("capacity")} for c in MODELS}}
    br.check_rule(models, PRICED)
    without = {cap for cap in OFFERED
               if br.rule_breaks(cap, PRICED[cap], [PRICED[cap]["base"]["price"]]
                                 + [br._job_cost(PRICED[cap], a) for a in PRICED[cap]["apps"]])}
    assert {"bria-video-bg-remove", "lipsync", "happywan-edit", "nano-banana-3", "ltx-q-t2v"} <= without


def _sweep_quantities(size: dict, args: dict, domain: tuple, prices: list[float]) -> list[float]:
    """ladder-scripts/verify.py: points as they are; a range every 0.01 unit and every 0.1% step, plus the quantity
    just above each price inside it (the cost is affine in the quantity there)."""
    if domain[0] == "pts":
        return list(domain[1])
    lo, hi = domain[1], domain[2]
    qs = {lo + 0.01 * i for i in range(int((hi - lo) / 0.01) + 1)} | {hi}
    q = lo
    while q < hi:
        qs.add(q)
        q *= 1.001
    c0, c1 = sv.request_cost(size, args, quantity=lo)[0], sv.request_cost(size, args, quantity=hi)[0]
    if c0 is not None and c1 is not None and c1 > c0:
        qs |= {min(hi, lo + (p + 1e-7 - c0) / (c1 - c0) * (hi - lo)) for p in prices if c0 <= p < c1}
    return sorted(qs)


@pytest.mark.parametrize("cap", sorted(OFFERED))
def test_every_fractional_job_size_of_every_model_meets_both_rules(cap):
    """The fine sweep of ladder-scripts/verify.py on the shipped tables: every tier x option set x item count, every
    fractional size fal accepts (prices/build_rates.rule_domain), costs up to one payment. Rule 2: an app covers it;
    rule 1: the cheapest covering app is within the bound. 0 breaks of either."""
    e, rec = MODELS[cap], PRICED[cap]
    size, prices = e["size"], sorted(_ladder(cap))
    breaks, checked = [], 0
    for args in br.rule_contexts(rec):
        domain = br.rule_domain(cap, rec, args)
        for q in _sweep_quantities(size, args, domain, prices):
            c, _, reason = sv.request_cost(size, args, quantity=q)
            if reason is not None or c > br.MAX_APP_USD + 1e-9:
                continue
            checked += 1
            covering = [p for p in prices if sv.covers(p, c)]
            if not covering:
                breaks.append(("rule 2", round(q, 4), c))
            elif covering[0] > sv.rule_bound(c) + 1e-9:
                breaks.append(("rule 1", round(q, 4), c, covering[0]))
            elif sv.covering_candidates(cap, e, c, doc=SIZES)[0][1] != covering[0]:
                breaks.append(("routing", round(q, 4), c, covering[0]))
    assert checked > 0 and breaks == [], (cap, breaks[:5])
