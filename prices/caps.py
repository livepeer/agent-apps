#!/usr/bin/env python3
"""caps.json is the one file a person edits for a fal capability (LPA-855 M1).

    python prices/caps.py            # write the inputs below from caps.json
    python prices/caps.py --check    # exit 1 if any input differs from caps.json

One row per capability holds everything about it: how people see it (`display`: name, provider and version),
what it makes (`output_kind`: image, video, audio, 3d, text or file)
and how (`modality`), whether it is offered (`status`: active or retired, optionally naming a `replacement`), the fal app settings (model_id, capacity, the arguments
fal-app applies), its provider cost, and its tier, option, minimum, fee and pin tables. This script writes
from it the files the existing generators read, so they are generated, never edited:

  fal-app/models.json                     each row's `fal` block (`price` and `size` are then filled by
                                          build_rates.py + sync_prices.py, as before)
  prices/inputs/catalogue-prices.json     each row's `cost`, plus the rows the catalogue leaves `unpriced`
  prices/inputs/agent-tiers-and-pins.json each row's `tiers`, `option_surcharges`, `min_billed_units`,
                                          `per_request_fees`, `reference_surcharges`, `resolution_pins`,
                                          `tier_pins`

A retired cap is written with capacity 0, so no runner registers it; build_schemas.py publishes its `status` and
`replacement` in schemas.json so the sdk-service can still list it and the agent can name the replacement.

Then build_rates.py, sync_prices.py, build_schemas.py and build_manifest.py run unchanged. The shared size-ladder
rules (phase1-variants.json) and fal's request schemas stay their own inputs: they are not facts about one cap.

caps.json was imported once from LPA-850 PR 1's inputs (rows, costs and tables, losslessly) and the retired
livepeer-agent lib/capabilities/registry.json (output_kind, modality; 15 caps it lacked were filled by hand).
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
OUTPUT_KINDS = ("image", "video", "audio", "3d", "text", "file")
STATUSES = ("active", "retired")
# Row fields about the cap itself; the rest of a row is what this script writes into the inputs.
META = ("display", "output_kind", "modality", "status", "replacement", "lora")
# How people see an active cap (prod's "new models" Discord thread, prices/model_cards.json).
DISPLAY_REQUIRED = ("name", "provider")
DISPLAY_FIELDS = DISPLAY_REQUIRED + ("version",)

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


def _ordered(caps: dict, field: str, order: list[str]) -> dict:
    have = {cap for cap, row in caps.items() if field in row}
    known = [cap for cap in order if cap in have]
    return {cap: caps[cap][field] for cap in known + sorted(have - set(known))}


def problems(caps: dict) -> list[str]:
    """Every row that breaks the rules, as one line each."""
    out = []
    for cap, row in caps.items():
        where = f"caps.json: {cap}"
        if "model_id" not in row.get("fal", {}):
            out.append(f"{where} has no fal.model_id")
        if "cost" in row and "unpriced" in row:
            out.append(f"{where} has both cost and unpriced")
        if row.get("output_kind") not in OUTPUT_KINDS:
            out.append(f"{where}: output_kind must be one of {', '.join(OUTPUT_KINDS)}")
        if not isinstance(row.get("modality"), str) or not row["modality"]:
            out.append(f"{where}: modality must be a nonempty string")
        status, replacement = row.get("status"), row.get("replacement")
        if status not in STATUSES:
            out.append(f"{where}: status must be one of {', '.join(STATUSES)}")
        elif status == "retired" and "replacement" in row:
            target = caps.get(replacement) if isinstance(replacement, str) else None
            if target is None or target.get("status") != "active":
                out.append(f"{where} is retired: replacement must name an active cap")
            elif target.get("output_kind") != row.get("output_kind"):
                out.append(f"{where} is retired: its replacement {replacement} makes {target.get('output_kind')}, "
                           f"not {row.get('output_kind')}")
        elif replacement is not None:
            out.append(f"{where} is active: only a retired cap has a replacement")
        if "lora" in row and row["lora"] is not True:
            out.append(f"{where}: lora, when present, must be true")
        display = row.get("display")
        if display is not None or status == "active":
            if not isinstance(display, dict):
                out.append(f"{where} is active: give it a display block, e.g. "
                           '{"name": "Seedance 2.6 · Text to video", "provider": "ByteDance", "version": "2.6"}')
            else:
                missing = [k for k in DISPLAY_REQUIRED if not isinstance(display.get(k), str) or not display[k].strip()]
                extra = sorted(set(display) - set(DISPLAY_FIELDS))
                if missing:
                    out.append(f"{where}: display needs a nonempty {' and '.join(missing)}")
                if extra:
                    out.append(f"{where}: display has unknown fields {', '.join(extra)}")
                if "version" in display and (not isinstance(display["version"], str) or not display["version"].strip()):
                    out.append(f"{where}: display.version, when present, must be a nonempty string")
    return out


def split(doc: dict) -> dict[pathlib.Path, str]:
    """The text of every input caps.json generates."""
    caps, headers, order = doc["caps"], doc["_headers"], doc["_order"]
    errors = problems(caps)
    if errors:
        raise ValueError("\n".join(errors))
    models = {**headers["models"], "models": {}}
    for cap, row in caps.items():
        fal = dict(row["fal"])
        if row["status"] == "retired":
            fal["capacity"] = 0  # no runner registers it
        models["models"][cap] = fal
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
    parser.add_argument("--check", action="store_true", help="exit 1 if an input differs from caps.json")
    args = parser.parse_args(argv)
    try:
        want = split(_load(CAPS))
    except ValueError as err:
        print(err, file=sys.stderr)
        return 1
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
