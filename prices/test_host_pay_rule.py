"""The host-pay rule (owner, LPA-819 v5, 2026-12-16): for every job size of an offered, size-priced model, the cheapest
app whose price covers the job is paid at most max(1.25 x its cost, its cost + $0.02).

place_rungs.py meets it for every model it can fit under MAX_APPS_PER_HOST and records the others in
inputs/rungs-v5.json `_placement.rule.left_over`. These tests hold the shipped ladders (fal-app/models.json) to it:
every model not left over meets it, every model left over really misses it (nothing is hidden there), and a model is
only left over when the host is full."""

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
LEFT = set(RUNGS["_placement"]["rule"]["left_over"])


def _ladder(cap: str) -> list[float]:
    return [price for _, price in sv.ladder(cap, MODELS[cap])]


def test_the_bound_is_125_percent_or_two_cents_more():
    assert (br.RULE_RATIO, br.RULE_SLACK_USD) == (1.25, 0.02)
    assert br.rule_bound(1.0) == pytest.approx(1.25)
    assert br.rule_bound(0.04) == pytest.approx(0.06)  # a small job: cost + $0.02 is the larger
    assert br.rule_bound(0.08) == pytest.approx(0.10)  # the two meet at $0.08


@pytest.mark.parametrize("cap", sorted(set(RULED) - LEFT))
def test_every_job_size_of_a_placed_model_runs_within_the_rule(cap):
    misses = br.rule_misses(PRICED[cap], _ladder(cap))
    assert misses == [], (cap, [(round(c, 6), q, a, p) for c, q, a, p in misses[:5]])


def test_a_model_left_over_really_misses_the_rule_and_only_because_the_host_is_full():
    assert LEFT <= set(RULED)
    assert all(br.rule_misses(PRICED[cap], _ladder(cap)) for cap in LEFT), \
        sorted(cap for cap in LEFT if not br.rule_misses(PRICED[cap], _ladder(cap)))
    if LEFT:
        assert RATES["_policy"]["apps_per_host"] == br.MAX_APPS_PER_HOST
    assert RUNGS["_placement"]["rule"]["met"] == len(set(RULED) - LEFT)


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
