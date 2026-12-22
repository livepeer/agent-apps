"""Stable managed-app routes and the append-only route ledger."""
import json
from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import route_table  # noqa: E402
from prepare import app_config  # noqa: E402

TABLE = route_table.load()
NAMES = route_table.catalog_names()


def test_routes_json_is_what_route_table_generates():
    assert route_table.main(["--check"]) == 0, "run runtime-app/route-table/route_table.py"


def test_prepared_routes_match_the_catalog_and_ledger(tmp_path):
    repo = HERE.parent.parent
    (tmp_path / "models.json").write_bytes((repo / "fal-app/models.json").read_bytes())
    (tmp_path / "tools.json").write_bytes((repo / "tool-app/capabilities.ffmpeg.json").read_bytes())
    config = app_config(tmp_path)
    for kind, entry in config.items():
        paths = {r["name"]: r["path"] for r in entry["routes"]}
        assert paths == {name: f"/apps/o{TABLE[kind][name]}" for name in NAMES[kind]}
        assert len(set(paths.values())) == len(paths)
    fal = {r["name"] for r in config["fal"]["routes"]}
    assert len(fal) == 737  # gemini-tts retired 2026-12-22 (fal shut the model down): its 19 apps stay empty until place_rungs.py runs again
    assert {n for n in fal if n.startswith("storyboard/falpay-")} == {
        n for n, v in TABLE["fal"].items() if 1049 <= v < 1078}
    reserved = set(TABLE["fal"]) - fal
    models = json.loads((repo / "fal-app/models.json").read_text())["models"]
    listed_by_catalog = {f"storyboard/fal-{c}--{v['label']}" for c, e in models.items() if e.get("capacity") != 0
                         for v in (e.get("size") or {}).get("variants") or []}
    for name in reserved:  # a reserved app is gone from the catalog, or sized by an input (never on LCC)
        cap = name.removeprefix("storyboard/fal-").split("--")[0]
        rule = (models.get(cap, {}).get("size") or {}).get("rule") or {}
        assert name not in listed_by_catalog or rule.get("kind") in ("input", "sum") or rule.get("inputs"), name


def test_an_app_without_a_number_fails_instead_of_shifting_others():
    with pytest.raises(ValueError, match="without a route number"):
        route_table.routes_for(TABLE, "fal", [*NAMES["fal"], "storyboard/fal-not-assigned"])
    grown = route_table.assign(TABLE, {"fal": ["storyboard/fal-not-assigned"]})
    assert grown["fal"]["storyboard/fal-not-assigned"] == TABLE["next"]["fal"] == 1326
    assert grown["next"]["fal"] == 1327
    assert all(grown["fal"][n] == v for n, v in TABLE["fal"].items())


def test_next_is_a_high_water_mark_even_with_a_gap():
    base = {k: dict(v) for k, v in TABLE.items()}
    base["next"]["fal"] += 1  # the previous ledger reserved a number without assigning it
    grown = route_table.assign(base, {"fal": ["storyboard/fal-brand-new"]})
    assert grown["fal"]["storyboard/fal-brand-new"] == base["next"]["fal"]
    assert route_table.append_problems(grown, base) == []
    grown["fal"]["storyboard/fal-brand-new"] -= 1
    assert route_table.append_problems(grown, base)


A, B = "storyboard/fal-h3-max-recast--768p5s", "storyboard/fal-h3-max-recast--768p14s"
FAL = TABLE["fal"]
NEXT_FAL = TABLE["next"]["fal"]


@pytest.mark.parametrize(("updates", "drop"), [
    ({}, None),
    ({A: FAL[B], B: FAL[A]}, None),
    ({B: FAL[A]}, None),
    ({"storyboard/fal-flux-dev": NEXT_FAL}, None),
    ({"storyboard/fal-brand-new": NEXT_FAL - 1}, max(FAL, key=FAL.__getitem__)),
], ids=["unchanged", "swap", "duplicate", "changed", "retired-then-new"])
def test_check_fails_on_a_hand_edit_that_moves_a_given_number(tmp_path, monkeypatch, updates, drop):
    path = tmp_path / "routes.json"
    data = route_table.load()
    if drop:
        del data["fal"][drop]
    data["fal"].update(updates)
    data["next"]["fal"] = max(NEXT_FAL, max(data["fal"].values()) + 1)
    path.write_text(route_table.render(data))
    monkeypatch.setattr(route_table, "TABLE", path)
    assert route_table.main(["--check"]) == (1 if updates else 0)


@pytest.mark.parametrize("base", ["", ":0", "HEAD^{tree}", "nonexistent-route-ledger-revision"])
def test_check_requires_a_base_commit(base):
    assert route_table.main(["--check", "--base", base]) == 1


def test_load_and_routes_for_refuse_duplicates(tmp_path):
    (tmp_path / "t.json").write_text('{"fal": {"a": 0, "a": 1}}')
    with pytest.raises(ValueError, match="twice"):
        route_table.load(tmp_path / "t.json")
    (tmp_path / "t.json").write_text('{"fal": {"a": 0, "b": 0}}')
    with pytest.raises(ValueError, match="given to both"):
        route_table.load(tmp_path / "t.json")
    with pytest.raises(ValueError, match="given to both"):
        route_table.routes_for({"fal": {"a": 0, "b": 0}}, "fal", ["a", "b"])
    with pytest.raises(ValueError, match="listed twice"):
        route_table.routes_for(TABLE, "fal", [A, A])
