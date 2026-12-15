#!/usr/bin/env python3
"""Stable /apps/oN routes for the managed apps (LPA-850 owner decision 2026-12-15).

    python runtime-app/route-table/route_table.py          # append a number for every new app
    python runtime-app/route-table/route_table.py --check  # exit 1 if an app in the catalogs has no number

routes.json maps each kind (fal, tools, daydream, daydream-livepeer) to {app name: N}, served at /apps/oN. It was
seeded with agent-apps origin/main 6e8f523's numbers (main-6e8f523.json). A number is never changed or reused:
an app that is no longer in a catalog keeps its entry, unused; a new app gets the next number after the highest
ever given. runtime-app/prepare.py reads it and fails on an app without a number.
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
sys.path.insert(0, str(RUNTIME))

from generate import DAYDREAM_PRICES, load_catalog_files  # noqa: E402

KINDS = ("fal", "tools", *DAYDREAM_PRICES)


def catalog_names(models=REPO / "fal-app/models.json", tools=REPO / "tool-app/capabilities.ffmpeg.json") -> dict:
    """Every managed app, per kind, in catalog order."""
    fal, tool_rows = load_catalog_files(models, tools)
    return {"fal": list(fal), "tools": list(tool_rows), **{k: list(v) for k, v in DAYDREAM_PRICES.items()}}


def load(path: Path = TABLE) -> dict:
    data = json.loads(path.read_text())
    return {kind: dict(data.get(kind) or {}) for kind in KINDS}


def assign(table: dict, names: dict) -> dict:
    """`table` with a new number, after the highest given, for each app it does not have. Nothing is renumbered."""
    out = {kind: dict(table.get(kind) or {}) for kind in KINDS}
    for kind in KINDS:
        routes = out[kind]
        for name in names.get(kind, []):
            if name not in routes:
                routes[name] = max(routes.values(), default=-1) + 1
    return out


def routes_for(table: dict, kind: str, names: list) -> list[dict]:
    """The runtime routes of `names`, in route order. Raises when an app has no number."""
    routes = table.get(kind) or {}
    missing = [n for n in names if n not in routes]
    if missing:
        raise ValueError(f"{kind} apps without a route number: {missing[:5]}; run runtime-app/route-table/route_table.py")
    return [{"name": n, "path": f"/apps/o{routes[n]}"} for n in sorted(names, key=routes.__getitem__)]


def render(table: dict) -> str:
    body = {kind: dict(sorted(table[kind].items(), key=lambda kv: kv[1])) for kind in KINDS}
    return json.dumps({"_what": __doc__.split("\n\n")[2].replace("\n", " ").strip(), **body}, indent=1) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    seed = TABLE if TABLE.exists() else HERE / "main-6e8f523.json"
    want = render(assign(load(seed), catalog_names()))
    current = TABLE.read_text() if TABLE.exists() else ""
    if current == want:
        return 0
    if args.check:
        print("routes.json is missing an app or differs; run runtime-app/route-table/route_table.py", file=sys.stderr)
        return 1
    TABLE.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
