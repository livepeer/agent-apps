"""prices/fal_sync.py: fal price and schema drift becomes a reviewed caps.json change (never underpay a host, never
overcharge a user). No network: fal is faked."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fal_sync as fs  # noqa: E402


def row(unit_usd=0.10, unit="second", min_q=5, default_q=5, tiers=None, tier=None, basis="provider_published",
        per_call=None, default_call=None, endpoint="fal-ai/x"):
    out = {"output_kind": "video", "modality": "t2v", "status": "active", "fal": {"model_id": endpoint, "capacity": 1},
           "cost": {"per_call_usd": per_call if per_call is not None else round(unit_usd * min_q, 10),
                    "cost_basis": basis, "unit_usd": unit_usd, "unit": unit, "min_quantity": min_q,
                    "default_quantity": default_q,
                    "default_per_call_usd": default_call if default_call is not None else round(unit_usd * default_q, 10)}}
    if tiers:
        out["tiers"] = {"param": "resolution", "tiers": tiers, "default_tier": tier}
        out["cost"]["tier"] = tier
    return out


def price(p, unit="second"):
    return {"unit_price": p, "unit": unit, "currency": "USD"}


# ---------------------------------------------------------------------------------------------------- arithmetic
def test_ceil_rounds_up_to_the_micro_dollar_and_ignores_float_noise():
    assert fs.ceil_usd(0.15 * 1.2) == 0.18  # 0.18000000000000002 is noise, not a micro-dollar
    assert fs.ceil_usd(0.1234561) == 0.123457
    assert fs.ceil_usd(0.0000001) == 0.000001


def test_a_fal_rise_moves_the_cap_by_fals_ratio_and_is_urgent():
    caps = {"a": row(0.10)}
    rows, found = fs.check_prices(caps, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.12)}, [])
    cost = rows["a"]["cost"]
    assert cost["unit_usd"] == 0.12 and cost["per_call_usd"] == 0.6 and cost["default_per_call_usd"] == 0.6
    assert [f.kind for f in found] == ["price"] and found[0].urgent


def test_a_fal_cut_lowers_the_cap_and_is_not_urgent():
    rows, found = fs.check_prices({"a": row(0.10)}, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.05)}, [])
    assert rows["a"]["cost"]["unit_usd"] == 0.05 and not found[0].urgent


def test_the_ratio_applies_even_when_our_unit_is_not_fals():
    # fal bills per video, we bill per second at 0.02 (a 5 s clip): a 50% rise is a 50% rise.
    caps = {"a": row(0.02, min_q=5, default_q=5)}
    rows, _ = fs.check_prices(caps, {"fal-ai/x": price(0.10, "video")}, {}, {"fal-ai/x": price(0.15, "video")}, [])
    assert rows["a"]["cost"]["unit_usd"] == 0.03


def test_tiers_move_together_and_the_unit_cost_follows_the_cap_tier():
    caps = {"a": row(0.15, tiers={"720p": 0.10, "1080p": 0.15, "4k": 0.35}, tier="1080p")}
    rows, _ = fs.check_prices(caps, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.20)}, [])
    assert rows["a"]["tiers"]["tiers"] == {"720p": 0.2, "1080p": 0.3, "4k": 0.7}
    assert rows["a"]["cost"]["unit_usd"] == 0.3


def test_fixed_fees_in_the_call_price_are_kept():
    # per call = 5 s x 0.10 + a 0.05 fee; fal doubles the per-second rate: the fee stays 0.05.
    caps = {"a": row(0.10, min_q=5, default_q=8, per_call=0.55, default_call=0.85)}
    rows, _ = fs.check_prices(caps, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.20)}, [])
    assert rows["a"]["cost"]["per_call_usd"] == 1.05 and rows["a"]["cost"]["default_per_call_usd"] == 1.65


def test_an_unchanged_price_is_silent_even_if_the_cap_differs_from_it():
    rows, found = fs.check_prices({"a": row(0.12)}, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.10)}, [])
    assert rows == {} and found == []


def test_a_held_cap_is_reported_never_rewritten():
    rows, found = fs.check_prices({"a": row(0.10)}, {"fal-ai/x": price(0.10)}, {"a": "negotiated"},
                                  {"fal-ai/x": price(0.2)}, [])
    assert rows == {} and found[0].kind == "held" and "negotiated" in found[0].note


def test_a_changed_fal_unit_needs_a_person():
    rows, found = fs.check_prices({"a": row(0.10)}, {"fal-ai/x": price(0.10)}, {}, {"fal-ai/x": price(0.5, "video")}, [])
    assert rows == {} and found[0].kind == "review" and "unit" in found[0].note


def test_an_endpoint_fal_does_not_price_gets_a_retire_note():
    rows, found = fs.check_prices({"a": row()}, {}, {}, {}, ["fal-ai/x"])
    assert rows == {} and found[0].kind == "retire" and "retire?" in found[0].note


# ---------------------------------------------------------------------------------------------------- baseline
def test_baseline_same_unit_plain_cap_is_set_to_fals_price():
    rows, found = fs.check_prices({"a": row(0.10)}, {}, {}, {"fal-ai/x": price(0.14, "seconds")}, [])
    assert rows["a"]["cost"]["unit_usd"] == 0.14 and found[0].kind == "baseline" and found[0].urgent


def test_baseline_that_already_matches_is_silent():
    rows, found = fs.check_prices({"a": row(0.10)}, {}, {}, {"fal-ai/x": price(0.10)}, [])
    assert rows == {} and found == []


def test_baseline_tiered_cap_is_only_flagged_and_names_underpay():
    caps = {"a": row(0.15, tiers={"720p": 0.10, "1080p": 0.15}, tier="1080p")}
    rows, found = fs.check_prices(caps, {}, {}, {"fal-ai/x": price(0.40)}, [])
    assert rows == {} and found[0].kind == "review" and found[0].urgent
    rows, found = fs.check_prices(caps, {}, {}, {"fal-ai/x": price(0.10)}, [])
    assert rows == {} and found == []  # fal's base price is one of our tiers


def test_baseline_with_another_unit_or_an_unverified_basis_is_only_flagged():
    rows, found = fs.check_prices({"a": row(0.10)}, {}, {}, {"fal-ai/x": price(1.0, "gpu-seconds")}, [])
    assert rows == {} and found[0].kind == "review"
    rows, found = fs.check_prices({"a": row(0.10, basis="legacy_unverified")}, {}, {}, {"fal-ai/x": price(0.2)}, [])
    assert rows == {} and found[0].kind == "review"


def test_retired_and_unpriced_caps():
    doc = {"caps": {"r": {**row(), "status": "retired"}, "u": {"status": "active", "fal": {"model_id": "fal-ai/u"},
                                                               "unpriced": "no list price"}}}
    assert set(fs.active_caps(doc)) == {"u"}
    rows, found = fs.check_prices(fs.active_caps(doc), {}, {}, {"fal-ai/u": price(0.1)}, [])
    assert rows == {} and found[0].kind == "info"


# ---------------------------------------------------------------------------------------------------- schemas
OPENAPI = {
    "paths": {"/fal-ai/x": {"post": {"requestBody": {"content": {"application/json": {
        "schema": {"$ref": "#/components/schemas/XInput"}}}}}}},
    "components": {"schemas": {"XInput": {"required": ["prompt"], "properties": {
        "prompt": {"type": "string"}, "duration": {"enum": ["5", "10"], "default": "5"}}}}},
}


def test_a_changed_schema_is_replaced_and_described():
    stored = {"a": {"endpoint": "fal-ai/x", "required": ["prompt"], "fields": {"prompt": {}}}}
    new, found = fs.check_schemas({"a": row()}, stored, lambda e: (200, OPENAPI))
    assert new["a"]["fields"]["duration"] == {"enum": ["5", "10"], "default": "5"}
    assert found[0].kind == "schema" and "added duration" in found[0].note


def test_a_cap_without_a_stored_schema_is_noted_not_added():
    new, found = fs.check_schemas({"a": row()}, {}, lambda e: (200, OPENAPI))
    assert new == {} and found[0].kind == "info" and "--refresh-schema" in found[0].note


def test_schema_404_is_retire_only_when_fal_does_not_price_it():
    stored = {"a": {"endpoint": "fal-ai/x", "required": [], "fields": {}}}
    _, found = fs.check_schemas({"a": row()}, stored, lambda e: (404, None), priced={"fal-ai/x"})
    assert found[0].kind == "info"
    _, found = fs.check_schemas({"a": row()}, stored, lambda e: (404, None), priced=set())
    assert found[0].kind == "retire"
    _, found = fs.check_schemas({"a": row()}, stored, lambda e: (404, None), priced=None)
    assert found[0].kind == "retire"


def test_a_schema_fal_fails_to_serve_is_kept():
    stored = {"a": {"endpoint": "fal-ai/x", "required": [], "fields": {}}}
    new, found = fs.check_schemas({"a": row()}, stored, lambda e: (503, None))
    assert new == {} and found[0].kind == "info"


# ---------------------------------------------------------------------------------------------------- fal client
def test_pricing_batch_falls_back_to_one_at_a_time_and_follows_pages(monkeypatch):
    calls = []

    def fake(url, headers, timeout=30):
        assert headers["Authorization"] == "Key k"
        calls.append(url)
        if url.count("endpoint_id=") > 1:
            return 404, {"error": {"type": "not_found"}}
        if "gone" in url:
            return 404, {"error": {"type": "not_found"}}
        if "cursor=c2" in url:
            return 200, {"prices": [], "next_cursor": None, "has_more": False}
        return 200, {"prices": [{"endpoint_id": "fal-ai/a", "unit_price": 0.1, "unit": "image", "currency": "USD"}],
                     "next_cursor": "c2", "has_more": True}

    monkeypatch.setattr(fs, "_get_json", fake)
    found, missing = fs.http_prices("k")(["fal-ai/a", "fal-ai/gone"])
    assert found == {"fal-ai/a": price(0.1, "image")} and missing == ["fal-ai/gone"]


def test_an_unreadable_pricing_api_stops_the_run(monkeypatch):
    monkeypatch.setattr(fs, "_get_json", lambda url, headers, timeout=30: (401, {"error": {"type": "authorization_error"}}))
    with pytest.raises(fs.FalError, match="401"):
        fs.http_prices("bad")(["fal-ai/a"])


# ---------------------------------------------------------------------------------------------------- run + report
def _args(tmp_path, dry_run):
    return argparse.Namespace(dry_run=dry_run, report=str(tmp_path / "r.md"), summary=str(tmp_path / "s.json"),
                              markup=0.0476, skip_schemas=True)


def _rise(caps_doc):
    """A fake pricing API on which the first plain priced cap's fal price rose 50% since it was seen."""
    cap, r = next((c, r) for c, r in fs.active_caps(caps_doc).items()
                  if "cost" in r and not r.get("tiers") and r["cost"]["unit_usd"] > 0)
    endpoint = r["fal"]["model_id"]
    seen = {endpoint: price(r["cost"]["unit_usd"], r["cost"]["unit"])}
    return cap, seen, lambda ids: ({endpoint: price(r["cost"]["unit_usd"] * 1.5, r["cost"]["unit"])} if endpoint in ids
                                   else {}, [])


def test_dry_run_writes_nothing_but_reports_the_urgent_cap(tmp_path, monkeypatch):
    doc = json.loads(fs.CAPS.read_text())
    cap, seen, fetch = _rise(doc)
    pricing = tmp_path / "fal-pricing.json"
    pricing.write_text(json.dumps({"hold": {}, "seen": seen}))
    monkeypatch.setattr(fs, "FAL_PRICING", pricing)
    before = {p: p.read_bytes() for p in fs.tracked_files() if p.exists()}
    summary = fs.run(_args(tmp_path, True), fetch, lambda e: (200, {}))
    assert {p: p.read_bytes() for p in fs.tracked_files() if p.exists()} == before
    assert summary["urgent"] == [cap] and summary["changed"] is False
    text = (tmp_path / "r.md").read_text()
    assert "Dry run" in text and "host underpaid: urgent" in text and f"`{cap}`" in text


def test_report_shows_old_and_new_user_price():
    f = fs.Finding("a", "fal-ai/x", "price", price(0.1), price(0.2), row(0.1)["cost"], row(0.2)["cost"])
    text = fs.report([f], 0.0476, False, None)
    assert "$0.1/second → $0.2/second" in text and "$0.5238 → $1.0476 (+100.0%)" in text
    assert "host underpaid: urgent" in text
