"""Test A and A2 of the LPA-819 v5 scorecard (rows H1, H2): no host is ever paid less than fal charges.

    python -m pytest prices -k covering -q -s     # test A, with its summary line

Test A: for every active, offered, priced model, every rated tier (and fal's default), every option and reference
count, every image count, and every allowed size from one unit (or less) to the model's max on a dense grid plus
every boundary, some app of the model has a price at least `request_cost`. 0 uncovered.
Test A2: Josh's 12/15 examples give our cost function's exact fal cost (the refusal half is in
fal-app/test_price_guard.py).
"""

from __future__ import annotations

import itertools
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import size_variants as sv  # noqa: E402

MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
RATES = br.load_rates()
SDK = json.loads((HERE / "size_variants.json").read_text())["models"]
SIZES = json.loads((HERE / "size_variants.json").read_text())
ACTIVE = {c: e for c, e in MODELS.items() if e.get("capacity") != 0}
PRICED = {c: e for c, e in ACTIVE.items() if isinstance(e.get("size"), dict) and not e["size"].get("exception")}
OFFERED = {c: e for c, e in PRICED.items() if c not in br.NOT_OFFERED}


def _quantities(size: dict) -> list[float]:
    """A dense grid from the smallest size to the max, plus every boundary: whole units, a few hundred even steps,
    the max and each tier's max, min_units, base_max, and just under and over each."""
    rule, limit = size["rule"], float(size["max"])
    if rule["kind"] == "fixed":
        return [1.0]
    if rule["kind"] == "count":
        return [float(n) for n in range(1, int(size.get("max_count", 1)) + 1)]
    edges = {limit, float(size.get("base_max") or 0), float((size["cost"].get("min_units")) or 0)}
    edges |= {float(v) for v in (size.get("tier_max") or {}).values()}
    if rule["kind"] == "frames":
        edges |= {n / float(rule["fps"]) for n in range(1, int(limit * float(rule["fps"])) + 2)}
    out = {limit * k / 400 for k in range(1, 401)}
    out |= {float(n) for n in range(1, int(limit) + 1)}
    if rule["kind"] == "characters":
        out |= {n / 1000 for n in range(1, 1001)}  # every character count up to 1,000
    for e in edges:
        out |= {e, e - 1e-6, e + 1e-6, e - 0.5, e + 0.5}
    return sorted(q for q in out if q > 0)


def _args_grid(size: dict):
    """Every tier value (None: fal's default), option set, reference count and image count the cost reads."""
    cost, rule = size["cost"], size["rule"]
    tier = cost.get("tier")
    tiers = [None] + (list(tier["rates"]) if tier else [])
    if tier and isinstance(tier.get("custom"), (int, float)):
        tiers.append({"width": 1536, "height": 1536})
    options = cost.get("options") or []
    option_sets = list(itertools.product(*[[None, o["when"]] for o in options])) or [()]
    item = cost.get("per_item")
    items = range(0, int(item["max"]) + 1) if item else [None]
    counts = [None]
    if rule["kind"] in ("megapixels",) or rule.get("per_count"):
        counts = list(range(1, int(size.get("max_count", 1)) + 1))
    for t, opts, n, k in itertools.product(tiers, option_sets, items, counts):
        args: dict = {}
        if t is not None:
            args[tier["param"]] = t
        for o, value in zip(options, opts):
            if value is not None:
                args[o["param"]] = value
        if n is not None:
            args[item["param"]] = ["x"] * n
        if k is not None:
            args[rule.get("count_param", "num_images")] = k
        yield args


def _uncovered(cap: str, entry: dict) -> tuple[int, list]:
    size = entry["size"]
    # Its own apps and, for an offered model, the shared price-step apps (LPA-819 d2): those cover a job whose real
    # cost rose above its own top app (fal-billing eval: ltx at its real output size).
    apps = sv.ladder(cap, entry) + (sv.shared_ladder(SIZES) if cap in sv.shared_models(SIZES) else [])
    top = max(p for _, p in apps)
    checked, missing = 0, []
    for args in _args_grid(size):
        for q in _quantities(size):
            a = dict(args)
            if size["rule"]["kind"] == "count":
                a["num_images"] = int(q)
            cost, _, reason = sv.request_cost(size, a, quantity=q)
            if reason is not None:
                continue  # not an allowed job (above a max, an unrated tier): refused, never run
            checked += 1
            if not sv.covers(top, cost):
                missing.append((q, a, round(cost, 6), top))
    return checked, missing


@pytest.mark.parametrize("cap", sorted(OFFERED))
def test_covering_every_allowed_job_of_every_offered_model_has_an_app(cap):
    checked, missing = _uncovered(cap, OFFERED[cap])
    assert checked > 0, cap
    assert missing == [], (cap, missing[:5])


def test_covering_summary_zero_uncovered_jobs(capsys):
    """One line for the scorecard (H1): models, jobs checked, uncovered (must be 0), apps per host."""
    total, uncovered = 0, 0
    for cap, entry in sorted(OFFERED.items()):
        checked, missing = _uncovered(cap, entry)
        total, uncovered = total + checked, uncovered + len(missing)
    apps = (sum(not e.get("managed_only") for e in ACTIVE.values())
            + sum(len(e["size"].get("variants") or []) for e in PRICED.values() if not e.get("managed_only"))
            + len(sv.shared_ladder(SIZES)))  # and the shared price-step apps (LPA-819 d2)
    with capsys.disabled():
        print(f"\ntest A (covering): {len(OFFERED)} offered models, {total} allowed jobs checked, "
              f"{uncovered} uncovered; {apps} apps per host (max {br.MAX_APPS_PER_HOST})")
    assert uncovered == 0 and apps <= br.MAX_APPS_PER_HOST
    assert apps == RATES["_policy"]["apps_per_host"]


def test_covering_the_not_offered_models_keep_their_base_app_alone():
    """nemotron-omni and Nano Banana 3 are not offered (decision 3): no app slot is spent on them (LPA-819 v5
    placement); their base app keeps main's price and fal-app's guard refuses a job it does not cover."""
    for cap in sorted(set(PRICED) & set(br.NOT_OFFERED)):
        assert PRICED[cap]["size"]["variants"] == [], cap


def test_covering_every_biggest_job_fits_one_payment():
    """Design item 5: the most expensive allowed job of every priced model costs at most MAX_APP_USD."""
    for cap, rec in RATES["models"].items():
        assert br._biggest_job(rec)[0] <= br.MAX_APP_USD + sv.EPSILON, cap
    for cap, entry in PRICED.items():
        assert max(p for _, p in sv.ladder(cap, entry)) <= br.MAX_APP_USD + sv.EPSILON, cap


def test_covering_tier_max_lowers_only_the_tiers_it_names():
    # At $15 an app no model needs a tier max (seedance-25 runs 30 s at 720p, $14.19); the mechanism still holds.
    assert MODELS["seedance-25-i2v"]["size"]["max"] == 30 and "tier_max" not in MODELS["seedance-25-i2v"]["size"]
    size = {**MODELS["seedance-25-i2v"]["size"], "tier_max": {"720p": 8.0}}
    assert sv.request_cost(size, {"duration": "30", "resolution": "480p"})[2] is None
    assert sv.request_cost(size, {"duration": "31", "resolution": "480p"})[2] == sv.ABOVE_MAX
    assert sv.request_cost(size, {"duration": "8", "resolution": "720p"})[2] is None
    assert sv.request_cost(size, {"duration": "9", "resolution": "720p"})[2] == sv.ABOVE_MAX
    assert sv.tier_limit(size, {"resolution": "720P"}) == 8.0 and sv.tier_limit(size, {"resolution": "480p"}) == 30
    # an input that could not be measured is bounded at its own tier's max
    lip = MODELS["happywan-extend"]["size"]
    args = {"prompt": "p", "video_url": "v", "resolution": "1080p", "duration": 5}
    # the source at its longest (30 s, fal's max) plus the 5 s extension: 35 billed seconds (review 2026-12-17: the
    # bound reads the input as a measured one is), at the list rate, and at half of it during fal's offer (until
    # 2027-01-14 00:00Z, less the hour a job may run)
    assert sv.bound_cost(lip, args, now=br.BUILD_CLOCK) == pytest.approx(0.2 * 35)
    assert sv.bound_cost(lip, args, now=br.HAPPYWAN_OFFER["until_unix"] - sv.OFFER_END_HORIZON_S - 1) == \
        pytest.approx(0.1 * 35)


def test_covering_prices_are_rounded_up_to_the_micro_dollar():
    """illusion-diffusion's catalogue price was its cost rounded down ($0.038095 for $0.0380952): no app covered it."""
    e = MODELS["illusion-diffusion"]
    cost, _, reason = sv.request_cost(e["size"], {})
    assert reason is None and sv.covers(e["price"], cost) and e["price"] == 0.038096
    for cap, entry in PRICED.items():
        for _, price in sv.ladder(cap, entry):
            assert round(price * 1e6, 6) == round(price * 1e6), (cap, price)


def test_covering_not_offered_is_published_for_sdk_service():
    """Decision 3: the usage-billed models (nano-banana-3 and -edit left the list: owner 2026-12-16, offered at 1K
    at the measured price) carry "offered": false in size_variants.json; every other entry is
    offered (the key is absent)."""
    marked = {c for c, e in SDK.items() if e.get("offered") is False}
    assert marked == set(br.NOT_OFFERED) and len(marked) == 12
    assert {"gemini-text", "gemini-text-openrouter"} <= marked
    assert all(SDK[c]["offered_why"] for c in marked)
    assert not [c for c, e in SDK.items() if "offered" in e and e["offered"] is not False]


# --- test A2: Josh's 12/15 examples (LPA-819) give our cost function's exact fal cost -----------------------------

JOSH = [
    ("flux-schnell", {"prompt": "p", "image_size": {"width": 512, "height": 512}}, 0.003),
    ("flux-dev", {"prompt": "p"}, 0.025),
    ("veo-t2v", {"prompt": "p", "duration": "8s", "resolution": "1080p", "generate_audio": True}, 1.20),
    ("chatterbox-tts", {"text": "x" * 2000}, 0.05),
    # fal's page: 121 frames at 1280 x 720, 111.5 megapixels rounded up to 112 x $0.0024075 (LPA-819 fal-billing eval);
    # resolution "auto" (the default) is priced at its 1920 x 1080 bound instead
    ("ltx-q-i2v", {"prompt": "p", "image_url": "https://x/i.png", "num_frames": 121,
                   "resolution": {"width": 1280, "height": 720}}, 112 * 0.0024075),
]


@pytest.mark.parametrize("cap,payload,cost", JOSH, ids=[j[0] for j in JOSH])
def test_a2_covering_josh_examples_cost_what_fal_publishes(cap, payload, cost):
    e = MODELS[cap]
    got, _, reason = sv.request_cost(e["size"], sv.fal_arguments(e, payload))
    assert reason is None and got == pytest.approx(cost, abs=5e-5), (cap, got)
    assert sv.covering(cap, e, got), cap  # and an app covers it


@pytest.mark.parametrize("cap", ["ltx-q-t2v", "ltx-q-i2v", "ltx-q-hdr"])  # ltx-q-extend retired 2026-12-17
def test_ltx_allows_a_full_15_second_shot(cap):
    """One shot is 3-15 s; at 24 fps a 15 s shot is 24 x 15 + 1 = 361 frames (15.04 s). It was refused above max
    (the longest allowed was 353 frames); 361 is now the max and a placed app covers it."""
    entry = MODELS[cap]
    cost, quantity, problem = sv.request_cost(entry["size"], {"prompt": "p", "num_frames": 361})
    assert problem is None and quantity == pytest.approx(361 / 24)
    assert sv.request_cost(entry["size"], {"prompt": "p", "num_frames": 362})[2] == sv.ABOVE_MAX
    assert sv.covering(cap, entry, cost)
