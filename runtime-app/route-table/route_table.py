#!/usr/bin/env python3
"""Stable /apps/oN routes for the managed apps (LPA-850 owner decision 2026-12-15).

    python runtime-app/route-table/route_table.py          # append a number for every new app
    python runtime-app/route-table/route_table.py --check  # check app coverage and preserve existing numbers

routes.json keeps every assigned route, including retired apps; numbers are never reused. New apps
get the next number for their kind. Use --base REV to check against another revision (default: HEAD).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parent
REPO = RUNTIME.parent
TABLE = HERE / "routes.json"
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
    return parse(path.read_text())


def parse(text: str) -> dict:
    data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    table = {kind: dict(data.get(kind) or {}) for kind in KINDS}
    nxt = data.get("next") or {}
    table["next"] = {}
    for kind in KINDS:
        _check_unique(kind, table[kind])
        top = max(table[kind].values(), default=-1) + 1
        number = nxt.get(kind)
        if type(number) is not int or number < top:
            raise ValueError(f"{kind} next {number!r} must be an integer at or above {top}")
        table["next"][kind] = number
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


def append_problems(table: dict, base: dict) -> list[str]:
    """Check existing assignments and the high-water mark for each kind."""
    out = []
    for kind in KINDS:
        limit = base["next"][kind]
        for name, number in base[kind].items():
            if table[kind].get(name) != number:
                out.append(f"{kind} {name!r} is pinned to o{number}, routes.json has {table[kind].get(name)!r}")
        for name, number in table[kind].items():
            if name not in base[kind] and number < limit:
                out.append(f"{kind} {name!r} takes o{number} below the base next {limit}")
        if table["next"][kind] < limit:
            out.append(f"{kind} next {table['next'][kind]} is below the base next {limit}")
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


def render(table: dict) -> str:
    body = {kind: dict(sorted(table[kind].items(), key=lambda kv: kv[1])) for kind in KINDS}
    nxt = {kind: table["next"][kind] for kind in KINDS}
    what = ("Every /apps/oN assignment by kind, including retired apps. "
            "Append new apps at next. Never change an assignment or reuse a number.")
    return json.dumps({"_what": what, "next": nxt, **body}, indent=1) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--base", default="HEAD", help="Git revision whose routes.json protects assigned numbers")
    args = parser.parse_args(argv)
    try:
        current = TABLE.read_text()
        seed = parse(current)
        base = subprocess.check_output(
            ["git", "-C", str(REPO), "cat-file", "blob",
             f"{args.base}^{{commit}}:runtime-app/route-table/routes.json"], text=True,
        )
        problems = append_problems(seed, parse(base))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"route table: {exc}", file=sys.stderr)
        return 1
    if problems:
        print("routes.json breaks the append-only ledger:\n  " + "\n  ".join(problems[:10]), file=sys.stderr)
        return 1
    want = render(assign(seed, catalog_names()))
    if current == want:
        return 0
    if args.check:
        print("routes.json is missing an app or differs; run runtime-app/route-table/route_table.py", file=sys.stderr)
        return 1
    TABLE.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
