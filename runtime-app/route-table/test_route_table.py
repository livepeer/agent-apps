"""Stable managed-app routes (LPA-850 owner decision 2026-12-15): every app main 6e8f523 served keeps its /apps/oN,
new apps are appended, and no number is reused.

Run:  python -m pytest runtime-app/route-table -q
"""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import route_table  # noqa: E402
from prepare import app_config  # noqa: E402

MAIN = route_table.load(HERE / "main-6e8f523.json")
TABLE = route_table.load()
NAMES = route_table.catalog_names()


def test_routes_json_is_what_route_table_generates():
    assert route_table.main(["--check"]) == 0, "run runtime-app/route-table/route_table.py"


def test_every_app_main_served_keeps_its_route_number():
    for kind in route_table.KINDS:
        for name, number in MAIN[kind].items():
            assert TABLE[kind][name] == number, (kind, name)


def test_new_apps_are_appended_after_mains_highest_and_no_number_is_reused():
    for kind in route_table.KINDS:
        top = max(MAIN[kind].values())
        new = [TABLE[kind][n] for n in TABLE[kind] if n not in MAIN[kind]]
        assert all(n > top for n in new), kind
        assert len(set(TABLE[kind].values())) == len(TABLE[kind]), kind  # unique, retired ones included
        assert set(NAMES[kind]) <= set(TABLE[kind]), kind


def test_the_prepared_config_serves_every_shared_app_on_mains_path(tmp_path):
    repo = HERE.parent.parent
    (tmp_path / "models.json").write_bytes((repo / "fal-app/models.json").read_bytes())
    (tmp_path / "tools.json").write_bytes((repo / "tool-app/capabilities.ffmpeg.json").read_bytes())
    config = app_config(tmp_path)
    for kind, routes in ((k, v["routes"]) for k, v in config.items()):
        paths = {r["name"]: r["path"] for r in routes}
        for name, number in MAIN[kind].items():
            if name in paths:
                assert paths[name] == f"/apps/o{number}", (kind, name)
        assert len(set(paths.values())) == len(paths)
    fal = {r["name"] for r in config["fal"]["routes"]}
    assert len(fal & set(MAIN["fal"])) == 193 and len(fal - set(MAIN["fal"])) == 50


def test_an_app_without_a_number_fails_instead_of_shifting_others():
    try:
        route_table.routes_for(TABLE, "fal", [*NAMES["fal"], "storyboard/fal-not-assigned"])
    except ValueError as exc:
        assert "without a route number" in str(exc)
    else:
        raise AssertionError("an unassigned app must fail")
    grown = route_table.assign(TABLE, {"fal": ["storyboard/fal-not-assigned"]})
    assert grown["fal"]["storyboard/fal-not-assigned"] == max(TABLE["fal"].values()) + 1
    assert all(grown["fal"][n] == v for n, v in TABLE["fal"].items())
