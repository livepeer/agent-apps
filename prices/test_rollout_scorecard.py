"""rollout_scorecard.py: the host, listing and change checks on synthetic stack answers (no network)."""

from __future__ import annotations

import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import rollout_scorecard as rs  # noqa: E402

CAPS = json.loads((HERE.parent / "caps.json").read_text())["caps"]
SCHEMAS = json.loads((HERE / "schemas.json").read_text())["caps"]


def _fleet(apps: dict, external: dict | None = None) -> dict:
    orchs = [{"host": f"orch-{i}", "source": "fleet",
              "runners": [{"app": a, "price_usd": p} for a, p in apps.items()]} for i in (1, 2)]
    if external is not None:
        orchs.append({"host": "api.x.livepeer.vip", "source": "external",
                      "runners": [{"app": a, "price_usd": p} for a, p in external.items()]})
    return {"orchestrators": orchs}


def test_a_host_registers_960_apps_the_29_shared_ones_included():
    want = rs.expected_apps()
    assert len(want) == 960
    assert sum(a.startswith("storyboard/falpay-c") for a in want) == 29
    assert not any(a.startswith("storyboard/falpay-falpay") for a in want)


def test_a_fleet_that_registers_the_release_passes_and_drift_fails():
    want = rs.expected_apps()
    apps = {a: (p if p is not None else 0.01) for a, p in want.items()}
    change = {"added": [], "retired": ["flux-3-t2v"], "repriced": []}
    retired = {c for c, r in CAPS.items() if r.get("status") == "retired"}
    card = rs.Card()
    rs.check_hosts(card, _fleet(apps), change, retired)
    assert card.level("hosts") == "PASS"

    stale = {**apps, "storyboard/fal-flux-3-t2v": 0.85, "storyboard/fal-flux-3-t2v--5s": 0.85}
    card = rs.Card()
    rs.check_hosts(card, _fleet(stale), change, retired)
    assert card.level("hosts") == "FAIL"
    assert any("still registers 2 apps of retired caps" in r["message"] for r in card.rows)

    wrong = {**apps, "storyboard/fal-ray-32-i2v": 0.6}  # the old flat price: the host would be paid the wrong amount
    card = rs.Card()
    rs.check_hosts(card, _fleet(wrong), change, retired)
    assert any("paid other than this release" in r["message"] for r in card.rows if r["level"] == "FAIL")

    missing = dict(apps)
    missing.pop("storyboard/fal-pixverse-v7-t2v")
    card = rs.Card()
    rs.check_hosts(card, _fleet(missing), change, retired)
    assert any("not registered" in r["message"] for r in card.rows if r["level"] == "FAIL")


def test_an_external_host_with_a_retired_app_only_warns():
    apps = {a: (p if p is not None else 0.01) for a, p in rs.expected_apps().items()}
    change = {"added": [], "retired": ["flux-3-t2v"], "repriced": []}
    retired = {c for c, r in CAPS.items() if r.get("status") == "retired"}
    card = rs.Card()
    rs.check_hosts(card, _fleet(apps, external={"storyboard/fal-flux-3-t2v": 0.85}), change, retired)
    assert card.level("hosts") == "WARN"


def test_the_listing_passes_on_the_release_and_ignores_an_outside_tool():
    rows = {c: dict(r) for c, r in SCHEMAS.items()}
    rows["hyperframes-render"] = {"name": "hyperframes-render", "kind": "tool", "source": "http://livebit.ca:9090"}
    card = rs.Card()
    rs.check_listing(card, rows, {"added": [], "retired": [], "repriced": []})
    assert card.level("listing") == "PASS"
    rows["seed3d-3-i3d"] = {**rows["seed3d-3-i3d"], "status": "retired"}
    card = rs.Card()
    rs.check_listing(card, rows, {"added": [], "retired": [], "repriced": []})
    assert card.level("listing") == "FAIL"


def test_changes_and_probes():
    before = {"a": {"status": "active", "cost": {"unit_usd": 1}}, "b": {"status": "active", "cost": {"unit_usd": 1}},
              "c": {"status": "active", "cost": {"unit_usd": 1}}}
    now = {"a": {"status": "retired", "replacement": "d"}, "b": {"status": "active", "cost": {"unit_usd": 2}},
           "c": {"status": "active", "cost": {"unit_usd": 1}}, "d": {"status": "active"}}
    assert rs.changes(before, now) == {"added": ["d"], "retired": ["a"], "repriced": ["b"]}
    out = rs.probes({"added": ["pixverse-v7-t2v"], "retired": [], "repriced": []}, rs.MARKUP)
    assert out and all(p["capability"] == "pixverse-v7-t2v" for p in out)
    for p in out:  # the Agent's estimate is the cost x the markup; the host is paid at least the cost
        assert p["estimate_usd"] == round(p["cost_usd"] * rs.MARKUP, 4) and p["host_pay_usd"] >= p["cost_usd"]


def test_the_new_and_retired_tables_pass_on_a_stack_serving_the_release_and_name_a_leftover():
    change = {"added": ["seedance-26-t2v"], "retired": ["seedance-mini-t2v"], "repriced": []}
    want = rs.expected_apps()
    card = rs.Card()
    rs.check_listing(card, {c: dict(r) for c, r in SCHEMAS.items()}, change)
    rs.check_routing(card, {"offerings": {c: {"app": rs.FAL + c} for c in CAPS}})
    rs.check_hosts(card, _fleet(want, {rs.FAL + "seedance-mini-t2v": 0.93}), change, {"seedance-mini-t2v"})
    card.fact("quote", "seedance-mini-t2v", offered=False, reason="retired", replacement="kling-o3-t2v")
    table = {"seedance-26-t2v": {"failed": 0, "host_pay_within_rule": True, "host_pay_over_cost_max": 1.0,
                                 "user_charge_min": 2.06, "user_charge_max": 15.44}}
    [new] = rs.new_models(card, change, table, rs.MARKUP)
    assert new["ok"] and new["on_hosts"] == "2/2" and new["listed"] and new["routed"]
    [old] = rs.retired_models(card, change)
    assert old["clean"] and old["fleet_hosts"] == 0 and old["external_hosts"] == 1  # external: advertised, not routed
    # a fleet host that keeps a retired app is not clean
    card = rs.Card()
    rs.check_hosts(card, _fleet({**want, rs.FAL + "seedance-mini-t2v": 0.93}), change, {"seedance-mini-t2v"})
    [old] = rs.retired_models(card, change)
    assert not old["clean"] and old["fleet_hosts"] == 2 and card.level("retired") == "FAIL"


def test_a_retired_name_the_sdk_refuses_passes_the_quote_check(tmp_path, monkeypatch):
    sample = tmp_path / "sample.json"
    sample.write_text('{"items": []}')
    monkeypatch.setattr(rs.cq, "SAMPLE", sample)
    monkeypatch.setattr(rs.cq, "post_quotes", lambda sdk, items, bearer: [
        {"capability": i["capability"], "offered": False, "reason": "retired", "replacement": "kling-o3-t2v"}
        for i in items])
    card = rs.Card()
    rs.check_quotes(card, "https://sdk.example", {"added": [], "retired": ["seedance-mini-t2v"], "repriced": []},
                    None, rs.MARKUP)
    assert card.level("quotes") == "PASS", [r for r in card.rows if r["level"] != "INFO"]
    # and one the SDK still quotes fails
    monkeypatch.setattr(rs.cq, "post_quotes", lambda sdk, items, bearer: [
        {"capability": i["capability"], "offered": True, "cost_usd": 1.0, "charge_usd": 1.05, "app": "x"}
        for i in items])
    card = rs.Card()
    rs.check_quotes(card, "https://sdk.example", {"added": [], "retired": ["seedance-mini-t2v"], "repriced": []},
                    None, rs.MARKUP)
    assert card.level("quotes") == "FAIL"


def test_the_inputs_check_fails_on_object_items_recorded_as_urls(tmp_path, monkeypatch):
    doc = {"components": {"schemas": {
        "V7Input": {"required": ["prompt"], "properties": {
            "prompt": {"type": "string"},
            "image_references": {"type": "array", "maxItems": 30, "items": {"$ref": "#/components/schemas/Ref"}}}},
        "Ref": {"required": ["image_url"], "properties": {"image_url": {"type": "string"}, "ref_name": {"type": "string"}}},
    }}}
    live = rs.add_cap.prune(doc, "pixverse/v7/reference-to-video")
    stale = {**live, "fields": {**live["fields"], "image_references": {**live["fields"]["image_references"],
                                                                       "items": "object"}}}
    change = {"added": ["pixverse-v7-ref2v"], "retired": [], "repriced": []}
    for recorded, level in ((live, "PASS"), (stale, "FAIL")):
        path = tmp_path / "fal-input-schemas.json"
        path.write_text(json.dumps({"caps": {"pixverse-v7-ref2v": recorded}}))
        monkeypatch.setattr(rs.add_cap, "FAL_INPUT", path)
        card = rs.Card()
        rs.check_inputs(card, change, fetch=lambda endpoint: doc)
        assert card.level("inputs") == level, card.rows
