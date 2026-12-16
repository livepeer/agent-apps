"""models.json prices come from the Agent's catalogue (catalogue-prices.json) through rates.json, never by hand.

Run:  python -m pytest prices/test_catalogue_prices.py -q
"""
import json
import re

import pytest

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import sync_prices  # noqa: E402


def _load(path):
    return json.loads(path.read_text())


def test_models_json_matches_the_catalogue():
    """A hand-edited models.json price (or a re-export that was not synced) fails here."""
    assert sync_prices.main(["--check"]) == 0, "run prices/sync_prices.py"


def test_catalogue_accounts_for_every_registered_capability():
    """Each capability is either priced by the catalogue or listed as unpriced with a reason, so a new
    models.json entry cannot silently keep a hand-written price."""
    models = set(_load(sync_prices.MODELS)["models"])
    catalogue = _load(sync_prices.CATALOGUE)
    priced, unpriced = set(catalogue["prices"]), set(catalogue["unpriced"])
    assert not priced & unpriced
    assert priced | unpriced == models
    assert all(reason.strip() for reason in catalogue["unpriced"].values())


def test_catalogue_records_where_it_came_from():
    source = _load(sync_prices.CATALOGUE)["_source"]
    assert source["repo"] == "livepeer/livepeer-agent"
    assert re.fullmatch(r"[0-9a-f]{40}", source["commit"])


def test_every_catalogue_price_is_a_positive_per_call_price():
    for cap, row in _load(sync_prices.CATALOGUE)["prices"].items():
        assert row["per_call_usd"] > 0, cap
        assert row["default_quantity"] > 0, cap
        assert row["unit"], cap


def test_the_network_is_never_paid_more_than_the_user_is_charged_for_the_smallest_call():
    """LPA-347: the network books one fixed price per call and the Agent bills per unit, so the network price is the
    provider cost of the smallest billable call, which is at most what that call (and so any call) is charged. The
    export also refused to write a catalogue where any probed request, at any size or tier, is charged less. The
    charge is now this cost times (1 + AGENT_PRICE_MARKUP), never below it (LPA-855), so the cost is what is checked."""
    for cap, row in _load(sync_prices.CATALOGUE)["prices"].items():
        assert row["per_call_usd"] <= row["default_per_call_usd"], cap
        assert row["min_quantity"] <= row["default_quantity"], cap


@pytest.mark.parametrize(
    "cap, charged",
    [
        # Measured on staging, recon run 85 (2026-11-06): the network booked $0.12 and $0.002 for these.
        ("grok-imagine-lite-t2v", 0.066),  # a 3 s video
        ("inworld-tts", 0.0002),  # one short line
    ],
)
def test_the_lpa_347_short_calls_book_no_more_than_they_were_charged(cap, charged):
    assert _load(sync_prices.CATALOGUE)["prices"][cap]["per_call_usd"] <= charged


def test_sync_sets_only_catalogue_priced_capabilities():
    models = {"models": {"a": {"model_id": "x/a", "price": 9.0}, "b": {"model_id": "x/b", "price": 7.0}}}
    out = sync_prices.synced(models, {"prices": {"a": {"per_call_usd": 0.25}}})
    assert out["models"]["a"]["price"] == 0.25
    assert out["models"]["b"]["price"] == 7.0
    assert models["models"]["a"]["price"] == 9.0, "the input is not mutated"


def test_sync_adds_a_price_where_models_json_had_none():
    out = sync_prices.synced({"models": {"a": {"model_id": "x/a"}}}, {"prices": {"a": {"per_call_usd": 0.5}}})
    assert out["models"]["a"]["price"] == 0.5


def test_sync_refuses_a_capability_models_json_does_not_register():
    with pytest.raises(ValueError, match="lacks"):
        sync_prices.synced({"models": {}}, {"prices": {"ghost": {"per_call_usd": 0.1}}})


@pytest.mark.parametrize("bad", [0, -0.1, None, "0.1", True])
def test_sync_refuses_a_non_positive_or_non_numeric_price(bad):
    with pytest.raises(ValueError, match="positive"):
        sync_prices.synced({"models": {"a": {"model_id": "x/a"}}}, {"prices": {"a": {"per_call_usd": bad}}})


# Retired in livepeer-agent #510 (LPA-319); the Agent refuses these ids by name (lib/sdk/suspended-capabilities.ts).
# Exact ids: heygen-translate-precision and heygen-translate-speed are live and must stay.
RETIRED = {
    "heygen-translate", "codeformer", "animatediff-t2v", "ccsr-upscale", "controlnet-canny", "photomaker",
    "pulid", "face-swap", "face-swap-image", "face-swap-video", "avatar-x-t2v", "avatar-x-ref2v",
}


def test_retired_capabilities_stay_out_of_every_fal_app_registry_and_the_catalogue():
    """Re-exporting the catalogue lists a retired id as `unpriced` when models.json still registers it, which
    is how one would creep back in. Both models.json and the export must stay free of them."""
    catalogue = _load(sync_prices.CATALOGUE)
    registry = set(_load(sync_prices.MODELS)["models"])
    assert not registry & RETIRED
    assert not (set(catalogue["prices"]) | set(catalogue["unpriced"])) & RETIRED
    assert {"heygen-translate-precision", "heygen-translate-speed"} <= registry


def test_a_base_price_is_never_below_the_catalogue_smallest_call():
    """LPA-819 phase 2: a base app is priced at the catalogue's smallest call, or (a cheap model, D3) at its largest
    job up to $0.25, which costs at least as much."""
    models = _load(sync_prices.MODELS)["models"]
    for cap, row in _load(sync_prices.CATALOGUE)["prices"].items():
        assert models[cap]["price"] >= row["per_call_usd"] - 1e-9, cap


def test_sync_writes_the_price_and_size_block_from_rates():
    rates = {"models": {"a": {"rule": {"kind": "fixed"}, "cost": {"unit_usd": 0.1}, "defaults": {}, "max": 1,
                              "base": {"rule": "largest job", "quantity": 1.0, "args": {}}, "apps": []}},
             "exceptions": {"b": "no rate"}}
    models = {"models": {"a": {"model_id": "x/a", "price": 9.0}, "b": {"model_id": "x/b", "price": 7.0}}}
    out = sync_prices.synced(models, {"prices": {"a": {"per_call_usd": 0.05}}}, rates)
    assert out["models"]["a"]["price"] == 0.1  # rates.json decides a sized model's base price
    assert out["models"]["a"]["size"]["variants"] == [] and out["models"]["a"]["size"]["base_max"] == 1.0
    assert out["models"]["b"]["size"] == {"exception": "no rate"} and out["models"]["b"]["price"] == 7.0


def test_a_capability_marked_unpriced_loses_its_old_price():
    models = {"models": {"a": {"model_id": "x/a", "price": 0.0398}, "b": {"model_id": "x/b", "price": 0.5},
                         "c": {"model_id": "x/c"}}}
    catalogue = {"prices": {"b": {"per_call_usd": 0.5}}, "unpriced": {"a": "no list price yet"}}
    out = sync_prices.synced(models, catalogue)["models"]
    assert "price" not in out["a"] and out["b"]["price"] == 0.5 and "price" not in out["c"]
