#!/usr/bin/env python3
"""Stable /apps/oN routes for the managed apps (LPA-850 owner decision 2026-12-15).

    python runtime-app/route-table/route_table.py          # append a number for every new app
    python runtime-app/route-table/route_table.py --check  # exit 1 if routes.json is stale or breaks a pin

routes.json maps each kind (fal, tools, daydream, daydream-livepeer) to {app name: N}, served at /apps/oN, and
keeps in `next` the lowest number not yet given per kind (a high-water mark: no number below it is ever given
again). It was seeded with agent-apps origin/main 6e8f523's numbers (main-6e8f523.json). A number is never changed
or reused: an app that is no longer in a catalog keeps its entry, unused; a new app gets `next`. pinned.json is the
committed record of every number already given (append only): --check fails if routes.json drops, changes or swaps
one of them, gives a number twice, or lowers `next`. runtime-app/prepare.py reads it and fails on an app without a
number.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parent
REPO = RUNTIME.parent
TABLE = HERE / "routes.json"
PINNED = HERE / "pinned.json"
sys.path.insert(0, str(RUNTIME))

from generate import DAYDREAM_PRICES, load_catalog_files  # noqa: E402

KINDS = ("fal", "tools", *DAYDREAM_PRICES)


def catalog_names(models=REPO / "fal-app/models.json", tools=REPO / "tool-app/capabilities.ffmpeg.json") -> dict:
    """Every managed app, per kind, in catalog order."""
    fal, tool_rows = load_catalog_files(models, tools)
    return {"fal": list(fal), "tools": list(tool_rows), **{k: list(v) for k, v in DAYDREAM_PRICES.items()}}


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"route table names {key!r} twice")
        out[key] = value
    return out


def _check_unique(kind: str, routes: dict) -> None:
    seen: dict = {}
    for name, number in routes.items():
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            raise ValueError(f"{kind} app {name!r} has route number {number!r}")
        if number in seen:
            raise ValueError(f"{kind} route o{number} is given to both {seen[number]!r} and {name!r}")
        seen[number] = name


def load(path: Path = TABLE) -> dict:
    """{kind: {name: N}, "next": {kind: N}}. Raises on a name or a number given twice, or a number at or above
    `next` (a file without `next`, main's, starts it after its highest number)."""
    data = json.loads(path.read_text(), object_pairs_hook=_no_duplicate_keys)
    table = {kind: dict(data.get(kind) or {}) for kind in KINDS}
    nxt = data.get("next") or {}
    table["next"] = {}
    for kind in KINDS:
        _check_unique(kind, table[kind])
        top = max(table[kind].values(), default=-1) + 1
        table["next"][kind] = nxt.get(kind, top)
        if table["next"][kind] < top:
            raise ValueError(f"{kind} next {table['next'][kind]} is not above every number given (o{top - 1})")
    return table


def assign(table: dict, names: dict) -> dict:
    """`table` with number `next` (then next + 1) for each app it does not have. Nothing is renumbered, and no
    number below `next` is given, even one whose app was dropped from the table."""
    out = {kind: dict(table.get(kind) or {}) for kind in KINDS}
    out["next"] = dict(table.get("next") or {})
    for kind in KINDS:
        routes = out[kind]
        nxt = max(out["next"].get(kind, 0), max(routes.values(), default=-1) + 1)
        for name in names.get(kind, []):
            if name not in routes:
                routes[name] = nxt
                nxt += 1
        out["next"][kind] = nxt
    return out


def pin_problems(table: dict, pinned: dict) -> list[str]:
    """Where `table` breaks a number already given (pinned.json): dropped, changed, or `next` lowered."""
    out = []
    for kind in KINDS:
        for name, number in pinned[kind].items():
            if table[kind].get(name) != number:
                out.append(f"{kind} {name!r} is pinned to o{number}, routes.json has {table[kind].get(name)!r}")
        if table["next"][kind] < pinned["next"][kind]:
            out.append(f"{kind} next {table['next'][kind]} is below the pinned {pinned['next'][kind]}")
    return out


def routes_for(table: dict, kind: str, names: list) -> list[dict]:
    """The runtime routes of `names`, in route order. Raises when an app has no number, a name is listed twice, or
    two apps share a number."""
    routes = table.get(kind) or {}
    _check_unique(kind, routes)
    if len(set(names)) != len(names):
        raise ValueError(f"{kind} apps listed twice: {sorted({n for n in names if names.count(n) > 1})[:5]}")
    missing = [n for n in names if n not in routes]
    if missing:
        raise ValueError(f"{kind} apps without a route number: {missing[:5]}; run runtime-app/route-table/route_table.py")
    return [{"name": n, "path": f"/apps/o{routes[n]}"} for n in sorted(names, key=routes.__getitem__)]


PINNED_WHAT = ("Every /apps/oN number ever given, per kind, and the high-water `next` (append only; LPA-850). "
               "route_table.py --check fails if routes.json drops, changes or swaps one of these, or lowers next. "
               "Only route_table.py --pin writes it, after a new app got its number.")


def render(table: dict, what: str | None = None) -> str:
    body = {kind: dict(sorted(table[kind].items(), key=lambda kv: kv[1])) for kind in KINDS}
    nxt = {kind: table["next"][kind] for kind in KINDS}
    what = what or __doc__.split("\n\n")[2].replace("\n", " ").strip()
    return json.dumps({"_what": what, "next": nxt, **body},
                      indent=1) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--pin", action="store_true", help="also record the new numbers in pinned.json")
    args = parser.parse_args(argv)
    try:
        seed = load(TABLE if TABLE.exists() else HERE / "main-6e8f523.json")
        pinned = load(PINNED) if PINNED.exists() else load(HERE / "main-6e8f523.json")
    except ValueError as exc:
        print(f"route table: {exc}", file=sys.stderr)
        return 1
    if problems := pin_problems(seed, pinned):
        print("routes.json breaks a number already given:\n  " + "\n  ".join(problems[:10]), file=sys.stderr)
        return 1
    table = assign(seed, catalog_names())
    want = render(table)
    current = TABLE.read_text() if TABLE.exists() else ""
    pinned_want = render({kind: {**pinned[kind], **table[kind]} for kind in KINDS} | {"next": table["next"]},
                         PINNED_WHAT)
    if args.check:
        if current != want:
            print("routes.json is missing an app or differs; run runtime-app/route-table/route_table.py",
                  file=sys.stderr)
            return 1
        if not PINNED.exists() or PINNED.read_text() != pinned_want:
            print("pinned.json does not record every number in routes.json; run route_table.py --pin",
                  file=sys.stderr)
            return 1
        return 0
    if current != want:
        TABLE.write_text(want)
    if args.pin:
        PINNED.write_text(pinned_want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
