#!/usr/bin/env python3
"""caps.json is the one file a person edits for a fal capability (LPA-855 M1).

    python prices/caps.py            # write the inputs below from caps.json
    python prices/caps.py --check    # exit 1 if any input differs from caps.json
    python prices/caps.py --import   # one time: build caps.json from the inputs below

One row per capability holds everything about it: the fal app settings (model_id, capacity, the arguments
fal-app applies), its provider cost, and its tier, option, minimum, fee and pin tables. This script writes
from it the files the existing generators read, so they are generated, never edited:

  fal-app/models.json                     each row's `fal` block (`price` and `size` are then filled by
                                          build_rates.py + sync_prices.py, as before)
  prices/inputs/catalogue-prices.json     each row's `cost`, plus the rows the catalogue leaves `unpriced`
  prices/inputs/agent-tiers-and-pins.json each row's `tiers`, `option_surcharges`, `min_billed_units`,
                                          `per_request_fees`, `reference_surcharges`, `resolution_pins`,
                                          `tier_pins`

Then build_rates.py, sync_prices.py, build_schemas.py and build_manifest.py run unchanged. The shared size-ladder
rules (phase1-variants.json) and fal's request schemas stay their own inputs: they are not facts about one cap.

The first version is lossless: `--import` then a plain run reproduces every input byte for byte, so the rebuilt
release is identical to LPA-850 PR 1. Later changes (cost only, without the retired Agent's baked-in margin;
`status` and `replacement`) change caps.json and are reviewed on their own.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CAPS = ROOT / "caps.json"
MODELS = ROOT / "fal-app" / "models.json"
CATALOGUE = HERE / "inputs" / "catalogue-prices.json"
TIERS = HERE / "inputs" / "agent-tiers-and-pins.json"

# agent-tiers-and-pins.json tables keyed by capability, in the file's order.
TABLES = (
    "tiers",
    "option_surcharges",
    "min_billed_units",
    "per_request_fees",
    "reference_surcharges",
    "resolution_pins",
    "tier_pins",
)


def _dump(doc: object) -> str:
    return json.dumps(doc, indent=2) + "\n"


def _load(path: pathlib.Path) -> dict:
    return json.loads(path.read_text())


def import_caps() -> dict:
    """caps.json from today's inputs. Row order follows fal-app/models.json."""
    models = _load(MODELS)
    catalogue = _load(CATALOGUE)
    tiers = _load(TIERS)
    rows: dict[str, dict] = {}
    for cap, row in models["models"].items():
        rows[cap] = {"fal": {k: v for k, v in row.items() if k not in ("price", "size")}}
    keyed = [("cost", catalogue["prices"]), ("unpriced", catalogue["unpriced"])]
    keyed += [(t, tiers[t]) for t in TABLES]
    for field, table in keyed:
        for cap, value in table.items():
            if cap not in rows:
                raise SystemExit(f"{field}: {cap} has no fal-app/models.json row")
            rows[cap][field] = value
    return {
        "_what": "One row per fal capability: the only file a person edits. prices/caps.py writes the "
        "fal-app/models.json app list and prices/inputs/{catalogue-prices,agent-tiers-and-pins}.json from it; "
        "never edit those (LPA-855).",
        "_headers": {
            "models": {k: v for k, v in models.items() if k != "models"},
            "catalogue": {k: v for k, v in catalogue.items() if k not in ("prices", "unpriced")},
            "tiers": {k: v for k, v in tiers.items() if k not in TABLES},
        },
        # Each input lists its rows in its own order; kept so the written files are unchanged byte for byte.
        "_order": {
            "cost": list(catalogue["prices"]),
            "unpriced": list(catalogue["unpriced"]),
            **{t: list(tiers[t]) for t in TABLES},
        },
        "caps": rows,
    }


def _ordered(caps: dict, field: str, order: list[str]) -> dict:
    have = {cap for cap, row in caps.items() if field in row}
    known = [cap for cap in order if cap in have]
    return {cap: caps[cap][field] for cap in known + sorted(have - set(known))}


def split(doc: dict) -> dict[pathlib.Path, str]:
    """The text of every input caps.json generates."""
    caps, headers, order = doc["caps"], doc["_headers"], doc["_order"]
    for cap, row in caps.items():
        if "model_id" not in row.get("fal", {}):
            raise ValueError(f"caps.json: {cap} has no fal.model_id")
        if "cost" in row and "unpriced" in row:
            raise ValueError(f"caps.json: {cap} has both cost and unpriced")
    models = {**headers["models"], "models": {}}
    for cap, row in caps.items():
        models["models"][cap] = dict(row["fal"])
    catalogue = {
        **headers["catalogue"],
        "prices": _ordered(caps, "cost", order["cost"]),
        "unpriced": _ordered(caps, "unpriced", order["unpriced"]),
    }
    tiers = dict(headers["tiers"])
    for t in TABLES:
        tiers[t] = _ordered(caps, t, order.get(t, []))
    return {MODELS: _dump(models), CATALOGUE: _dump(catalogue), TIERS: _dump(tiers)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 if an input differs from caps.json")
    mode.add_argument("--import", dest="do_import", action="store_true", help="build caps.json from the inputs")
    args = parser.parse_args(argv)
    if args.do_import:
        CAPS.write_text(_dump(import_caps()))
        return 0
    want = split(_load(CAPS))
    if args.check:
        stale = [p for p, text in want.items() if p != MODELS and p.read_text() != text]
        # models.json also carries `price` and `size` (sync_prices.py): compare the rows without them.
        have = {c: {k: v for k, v in r.items() if k not in ("price", "size")} for c, r in _load(MODELS)["models"].items()}
        if have != json.loads(want[MODELS])["models"]:
            stale.append(MODELS)
        for p in stale:
            print(f"{p.relative_to(ROOT)} differs from caps.json; run prices/caps.py", file=sys.stderr)
        return 1 if stale else 0
    # models.json `price` and `size` are kept until sync_prices.py rewrites them.
    old = _load(MODELS)["models"]
    models = json.loads(want[MODELS])
    for cap, row in models["models"].items():
        prev = old.get(cap, {})
        merged = {}
        for k in prev:  # keep the file's key order, so the rebuilt release is unchanged
            if k in row or k in ("price", "size"):
                merged[k] = row.get(k, prev[k])
        merged.update({k: v for k, v in row.items() if k not in merged})
        models["models"][cap] = merged
    want[MODELS] = json.dumps(models, indent=2) + "\n"
    for p, text in want.items():
        if p.read_text() != text:
            p.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
