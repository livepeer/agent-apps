#!/usr/bin/env python3
"""Set each models.json `price` from catalogue-prices.json: the network is paid the catalogue's provider cost.

    python fal-app/sync_prices.py          # rewrite models.json
    python fal-app/sync_prices.py --check  # exit 1 if models.json has drifted

catalogue-prices.json is exported from livepeer-agent (export_catalogue_prices.ts, which records the commit). The
Agent's catalogue is the source of truth: a price is changed there and re-exported, never edited in models.json.
models.json advertises one fixed USD price per call (unit `fixed`), so `price` is the provider cost (the Agent's cost
basis, without its markup) of one call at its default request; the user is charged that cost plus the Agent's markup.
A capability the catalogue does not price keeps whatever models.json has.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
MODELS = HERE / "models.json"
CATALOGUE = HERE / "catalogue-prices.json"


def synced(models: dict, catalogue: dict) -> dict:
    """models.json with every catalogue-priced capability's `price` set to its per-call price.

    A catalogue price for a capability models.json does not register is an error: the export is
    taken from models.json's own capability list, so it means one of the two files is stale."""
    prices = catalogue["prices"]
    unknown = sorted(set(prices) - set(models["models"]))
    if unknown:
        raise ValueError(f"catalogue-prices.json prices capabilities models.json lacks: {unknown}")
    out = json.loads(json.dumps(models))
    for cap, meta in out["models"].items():
        if cap not in prices:
            continue
        per_call = prices[cap]["per_call_usd"]
        if not isinstance(per_call, (int, float)) or isinstance(per_call, bool) or not per_call > 0:
            raise ValueError(f"{cap}: per_call_usd must be a positive number, got {per_call!r}")
        meta["price"] = per_call
    return out


def render(doc: dict) -> str:
    """The exact text of models.json (two-space indent, trailing newline)."""
    return json.dumps(doc, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail instead of writing when models.json differs")
    args = parser.parse_args(argv)
    current = MODELS.read_text()
    want = render(synced(json.loads(current), json.loads(CATALOGUE.read_text())))
    if current == want:
        return 0
    if args.check:
        print("models.json prices differ from catalogue-prices.json; run sync_prices.py", file=sys.stderr)
        return 1
    MODELS.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
