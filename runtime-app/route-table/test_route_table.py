"""Stable managed-app routes (LPA-850 owner decision 2026-12-15): every app main 6e8f523 served keeps its /apps/oN,
new apps are appended, and no number is reused.

Run:  python -m pytest runtime-app/route-table -q
"""
import json
from pathlib import Path
import shutil
import sys

import pytest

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
    # #15: 46 new apps (44 plus the two qwen-image-3 2K rungs, o286 and o287); the 6 new input-length variants keep
    # their numbers but are not listed (never on LCC). LPA-855 M4 (#17): 41 of main's apps are retired caps (capacity
    # 0) and their rungs, and two newer apps (o250, o251: ltx-25-t2v-fast rungs) are retired too. Retired apps keep
    # their numbers and are not listed. Appended after #15's numbers: o288-o301 Kling 4.5 and HappyWan t2v/i2v,
    # o302-o315 HappyWan edit/extend/ref2v and Nano Banana 3. HappyWan edit/extend rungs are sized by input length
    # (never on LCC), so they get none. LPA-819 v5 (apps placed from 30 days of jobs): o316-o354 are the new rungs
    # that run on LCC (sonilo-v2m--120s reads its length from the video: none); the rungs it drops keep their numbers, reserved and not listed, and four of main's phase-1 names are dropped
    # (kling-v3-turbo-i2v--5s, seedance-25-i2v--5s, sonilo-t2m--60s, veo-t2v--6s) while five return at their
    # phase-1 job (the 5000c TTS and 16mp flux names). The host-pay rule (LPA-819 v5, 2026-12-16; node >= v1.0.13,
    # 960 apps per host): o355-o880 are the rungs that let every size-priced model serve every job size within 1.25x
    # (+$0.02) of its cost, no app above $15; 14 more of main's phase-1 names are rungs again, and the rungs it
    # replaces keep their numbers, reserved and not listed.
    # Review 2026-12-16 (the rule at every character, frame, second and option): o881-o1048 are the rungs that needs;
    # the 30-day overpay rungs and nine phase-1 names they replace keep their numbers, reserved and not listed.
    # LPA-819 d2 (2026-12-17): o1049-o1077 are the 29 shared price-step apps (storyboard/falpay-c<cents>); the 29
    # idle rungs they let go (17 of them listed here before) keep their numbers, reserved and not listed. The fal-billing
    # eval (2026-12-17): cosmos-3-i2v bills whole seconds, so its five fractional-second rungs are retired the same way.
    # Catalog change 2026-12-17 (24 caps retired, 15 added, placed again from 30 days of jobs): o1078-o1298 are the
    # 221 new apps (the new caps' rungs and the rungs the freed slots buy); the retired caps' apps and the rungs the
    # placement drops keep their numbers, reserved and not listed. Seedance 2.6 (2026-12-18): o1299-o1325 are its 27
    # apps (three base apps and 24 720p rungs); Seedance 2.0 Mini's apps, retired (five of them main's), keep their
    # numbers, not listed.
    assert len(fal & set(MAIN["fal"])) == 128 and len(fal - set(MAIN["fal"])) == 628
    assert {n for n in fal if n.startswith("storyboard/falpay-")} == {
        n for n, v in TABLE["fal"].items() if 1049 <= v < 1078}
    assert {v for n, v in TABLE["fal"].items() if v >= 1078} == set(range(1078, 1326))
    reserved = set(TABLE["fal"]) - fal - set(MAIN["fal"])
    assert len(reserved) == 462  # 440, + 22 Seedance 2.0 Mini apps not on main (2026-12-18)
    # every number reserved before stays reserved
    assert {TABLE["fal"][n] for n in reserved} >= {
        236, 237, 248, 249, 250, 251, 252, 253, 254, 255, 256, 259, 260, 262, 266, 267, 271, 273, 274, 275, 276, 277,
        278, 279, 280, 281, 282, 286, 290, 294, 297, 300, 306, 309, 310, 311, 313, 314, 315, 320, 321, 322, 323, 339,
        340, 341, 352}
    models = json.loads((repo / "fal-app/models.json").read_text())["models"]
    listed_by_catalog = {f"storyboard/fal-{c}--{v['label']}" for c, e in models.items() if e.get("capacity") != 0
                         for v in (e.get("size") or {}).get("variants") or []}
    for name in reserved:  # a reserved app is gone from the catalog, or sized by an input (never on LCC)
        cap = name.removeprefix("storyboard/fal-").split("--")[0]
        rule = (models.get(cap, {}).get("size") or {}).get("rule") or {}
        assert name not in listed_by_catalog or rule.get("kind") in ("input", "sum") or rule.get("inputs"), name


def test_an_app_without_a_number_fails_instead_of_shifting_others():
    try:
        route_table.routes_for(TABLE, "fal", [*NAMES["fal"], "storyboard/fal-not-assigned"])
    except ValueError as exc:
        assert "without a route number" in str(exc)
    else:
        raise AssertionError("an unassigned app must fail")
    grown = route_table.assign(TABLE, {"fal": ["storyboard/fal-not-assigned"]})
    assert grown["fal"]["storyboard/fal-not-assigned"] == TABLE["next"]["fal"] == 1326
    assert grown["next"]["fal"] == 1327
    assert all(grown["fal"][n] == v for n, v in TABLE["fal"].items())


PINNED = route_table.load(route_table.PINNED)


def test_every_number_already_given_is_pinned():
    """pinned.json: main's numbers plus o236-o1325, and routes.json keeps every one of them."""
    for kind in route_table.KINDS:
        assert {n: v for n, v in PINNED[kind].items() if n in MAIN[kind]} == MAIN[kind], kind
        assert PINNED[kind] == {n: TABLE[kind][n] for n in PINNED[kind]}, kind
    assert sorted(PINNED["fal"].values()) == list(range(1326)) and PINNED["next"]["fal"] == 1326
    assert route_table.pin_problems(TABLE, PINNED) == []


def test_next_is_a_high_water_mark_a_dropped_top_number_is_not_given_again():
    table = {k: dict(v) for k, v in TABLE.items()}
    top = max(table["fal"], key=table["fal"].get)
    del table["fal"][top]
    grown = route_table.assign(table, {"fal": ["storyboard/fal-brand-new"]})
    assert grown["fal"]["storyboard/fal-brand-new"] == 1326
    assert route_table.pin_problems(grown, PINNED)  # and dropping a given number fails --check


def _edit(tmp_path, monkeypatch, change):
    """--check on a hand-edited copy of routes.json (pinned.json untouched)."""
    for name in ("routes.json", "pinned.json"):
        shutil.copy(HERE / name, tmp_path / name)
    data = json.loads((tmp_path / "routes.json").read_text())
    change(data)
    (tmp_path / "routes.json").write_text(json.dumps(data, indent=1) + "\n")
    monkeypatch.setattr(route_table, "TABLE", tmp_path / "routes.json")
    monkeypatch.setattr(route_table, "PINNED", tmp_path / "pinned.json")
    return route_table.main(["--check"])


A, B = "storyboard/fal-h3-max-recast--768p5s", "storyboard/fal-h3-max-recast--768p14s"


def _swap(d):
    d["fal"][A], d["fal"][B] = d["fal"][B], d["fal"][A]


def _duplicate(d):
    d["fal"][B] = d["fal"][A]


def _changed(d):
    d["fal"]["storyboard/fal-flux-dev"] = 900
    d["next"]["fal"] = 901


def _retired_then_new(d):
    top = max(d["fal"], key=d["fal"].get)
    del d["fal"][top]
    d["next"]["fal"] = max(d["fal"].values()) + 1
    d["fal"]["storyboard/fal-brand-new"] = d["next"]["fal"]
    d["next"]["fal"] += 1


@pytest.mark.parametrize("change", [lambda d: None, _swap, _duplicate, _changed, _retired_then_new],
                         ids=["unchanged", "swap", "duplicate", "changed", "retired-then-new"])
def test_check_fails_on_a_hand_edit_that_moves_a_given_number(tmp_path, monkeypatch, change):
    assert _edit(tmp_path, monkeypatch, change) == (0 if change.__name__ == "<lambda>" else 1)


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
