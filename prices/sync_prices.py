#!/usr/bin/env python3
"""Set each fal-app/models.json `price` and `size` block from rates.json, and write prices/size_variants.json.

    python prices/sync_prices.py          # rewrite fal-app/models.json and prices/size_variants.json
    python prices/sync_prices.py --check  # exit 1 if either has drifted

LPA-819 phase 2: rates.json (built by build_rates.py from catalogue-prices.json, the Agent's tier tables and fal's
schema) is the rate table. A model it prices gets its base `price` (the catalogue's smallest call, or for a cheap
model the cost of its largest job) and a `size` block: how to read a request's quantity, the cost per unit, fal's
defaults to inject, the largest quantity allowed, and its price ladder (variants). A model rates.json lists under
`exceptions` gets `size: {"exception": <reason>}`: its jobs keep today's base app and price, logged as unpriced.

inputs/catalogue-prices.json was exported from the retired livepeer-agent repo (its `_source` records the commit).
It is now written from caps.json by prices/caps.py (LPA-855): a price is changed in caps.json by PR and rebuilt,
never edited here or in models.json.
models.json advertises one fixed USD price per call (unit `fixed`), so `price` is the provider cost (the Agent's cost
basis, without its markup) of one call at its default request; the user is charged that cost plus the Agent's markup.
A capability the catalogue does not price keeps whatever models.json has.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
MODELS = HERE.parent / "fal-app" / "models.json"
CATALOGUE = HERE / "inputs" / "catalogue-prices.json"
RATES = HERE / "rates.json"
SDK_SIZES = HERE / "size_variants.json"

sys.path.insert(0, str(HERE))
import size_variants as sv  # noqa: E402

# Catalog arguments fal-app applies before it sizes a request; sdk-service needs the same to size it identically.
CATALOG_ARGS = ("default_args", "extra_args", "source_key", "source_is_list")


def _price(cost: float) -> float:
    """A cost rounded UP to a whole micro-dollar, so a price never falls below the cost it is set from."""
    return math.ceil(round(cost * 1e6, 4)) / 1e6


def _job_price(size: dict, job: dict) -> float:
    cost, _, reason = sv.request_cost(size, dict(job["args"]), quantity=float(job["quantity"]))
    if reason:
        raise ValueError(f"a rates.json job cannot be priced ({reason}): {job}")
    return _price(cost)


def _base_max(size: dict, price: float) -> float:
    """The largest quantity the base price covers at fal's defaults (0 when even the smallest does not)."""
    rule, limit = size["rule"], float(size["max"])
    if rule["kind"] in ("fixed", "count"):
        return 1.0
    best, step = 0.0, (0.001 if rule["kind"] == "characters" else 1.0)
    q = step
    while q <= limit + sv.EPSILON:
        cost, _, reason = sv.request_cost(size, {}, quantity=q)
        if reason or not sv.covers(price, cost):
            break
        best = round(q, 3)
        q += step if q < 60 or rule["kind"] == "characters" and q < 1 else step * (1 if q < 600 else 10)
    return best


def size_block(rec: dict) -> tuple[float, dict]:
    """(base price, models.json size block) for one rates.json model."""
    size = {k: rec[k] for k in ("rule", "cost", "defaults", "max", "tier_max") if k in rec}
    if "default_why" in size.get("rule", {}):  # rates.json's note on a replaced "auto" default, not a pricing input
        size["rule"] = {k: v for k, v in size["rule"].items() if k != "default_why"}
    if "max_count" in rec:
        size["max_count"] = rec["max_count"]
    base = rec["base"]
    price = float(base["price"]) if "price" in base else _job_price(size, base)
    variants = sorted(
        (
            {"label": a["label"], "price": _job_price(size, a),
             **({"phase1_max": a["phase1_max"]} if "phase1_max" in a else {})}
            for a in rec["apps"]
        ),
        key=lambda v: v["price"],
    )
    if "phase1_rule" in rec:
        size["phase1_rule"] = rec["phase1_rule"]
    size["base_max"] = _base_max(size, price)
    size["variants"] = variants
    return price, size


def synced(models: dict, catalogue: dict, rates: dict | None = None):
    """_synced at the list rates (size_variants.LIST_CLOCK): app prices never depend on the day a build runs."""
    with sv.clock_at(sv.LIST_CLOCK):
        return _synced(models, catalogue, rates)


def _synced(models: dict, catalogue: dict, rates: dict | None = None) -> dict:
    """models.json with every priced capability's `price` and `size` set from rates.json (and, for a capability
    rates.json does not size, `price` from the catalogue's per-call price).

    A catalogue price for a capability models.json does not register is an error: the export is
    taken from models.json's own capability list, so it means one of the two files is stale."""
    prices = catalogue["prices"]
    unknown = sorted(set(prices) - set(models["models"]))
    if unknown:
        raise ValueError(f"catalogue-prices.json prices capabilities models.json lacks: {unknown}")
    sized = (rates or {}).get("models") or {}
    exceptions = (rates or {}).get("exceptions") or {}
    unpriced = catalogue.get("unpriced") or {}
    out = json.loads(json.dumps(models))
    for cap, meta in out["models"].items():
        meta.pop("size", None)
        if cap in sized:
            meta["price"], meta["size"] = size_block(sized[cap])
        elif cap in prices:
            per_call = prices[cap]["per_call_usd"]
            if not isinstance(per_call, (int, float)) or isinstance(per_call, bool) or not per_call > 0:
                raise ValueError(f"{cap}: per_call_usd must be a positive number, got {per_call!r}")
            meta["price"] = per_call
        if cap in unpriced and cap not in prices:
            meta.pop("price", None)  # explicitly unpriced: no price survives from before (caps.py keeps the old one)
        if cap in exceptions:
            meta["size"] = {"exception": exceptions[cap]}
        if cap in prices and not isinstance(prices[cap]["per_call_usd"], (int, float)):
            raise ValueError(f"{cap}: per_call_usd must be a number")
    out.pop("shared", None)
    if (rates or {}).get("shared"):
        out["shared"] = shared_block(rates["shared"], out["models"])
    return out


def shared_block(shared: dict, models: dict) -> dict:
    """The shared price-step apps (rates.json `shared`) as fal-app and sdk-service read them: the app prefix, the
    payload field naming the model, the rule, the apps (cheapest first) and the models a shared app may run."""
    unknown = sorted(set(shared["models"]) - set(models))
    if unknown:
        raise ValueError(f"shared models names capabilities models.json lacks: {unknown}")
    return {k: shared[k] for k in ("_what", "app_prefix", "capability_field", "rule", "apps", "models")}


def sdk_sizes(models: dict, not_offered: dict | None = None) -> dict:
    """prices/size_variants.json (sdk-service's table): each sized model's size block and the catalog arguments
    fal-app applies. A model rates.json lists under `_policy.not_offered` (LPA-819 plan v5, owner decision 3) also
    carries `"offered": false` and `"offered_why"`: sdk-service refuses it before any payment. Every other entry
    is offered; the key is absent."""
    not_offered = not_offered or {}
    unknown = sorted(set(not_offered) - set(models["models"]))
    if unknown:
        raise ValueError(f"not_offered names capabilities models.json lacks: {unknown}")
    out = {}
    for cap, meta in sorted(models["models"].items()):
        if "size" not in meta:
            if cap in not_offered:
                raise ValueError(f"{cap}: not offered, but it has no size block to carry the mark")
            continue
        entry = {"size": meta["size"]}
        if "price" in meta:
            entry["price"] = meta["price"]
        entry.update({k: meta[k] for k in CATALOG_ARGS if k in meta})
        if cap in not_offered:
            entry["offered"] = False
            entry["offered_why"] = not_offered[cap]
        out[cap] = entry
    doc = {
        "_what": "Generated from fal-app/models.json by prices/sync_prices.py in livepeer/agent-apps (LPA-819, "
        "LPA-850): each size-priced model's base price, size block and the catalog arguments fal-app applies before "
        "it sizes a request. A model marked \"offered\": false is not offered (LPA-819 v5 decision 3: usage-billed, "
        "no provable cost): sdk-service refuses it before payment. Do not edit; sdk-service reads it from the "
        "agent-apps release it is pinned to.",
        "models": out,
    }
    if models.get("shared"):
        doc["shared"] = models["shared"]  # the shared price-step apps (size_variants.shared_ladder reads it)
    return doc


def render_sdk(doc: dict) -> str:
    lines = ["{", f' "_what": {json.dumps(doc["_what"])},', ' "models": {']
    items = list(doc["models"].items())
    for i, (cap, entry) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(f"  {json.dumps(cap)}: {json.dumps(entry, sort_keys=True)}{comma}")
    if "shared" in doc:
        lines += [" },", f' "shared": {json.dumps(doc["shared"], sort_keys=True)}', "}"]
    else:
        lines += [" }", "}"]
    return "\n".join(lines) + "\n"


def render(doc: dict) -> str:
    """The exact text of models.json (two-space indent, trailing newline)."""
    return json.dumps(doc, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail instead of writing when a file differs")
    args = parser.parse_args(argv)
    current = MODELS.read_text()
    rates = json.loads(RATES.read_text()) if RATES.exists() else None
    models = synced(json.loads(current), json.loads(CATALOGUE.read_text()), rates)
    want = render(models)
    want_sdk = render_sdk(sdk_sizes(models, ((rates or {}).get("_policy") or {}).get("not_offered")))
    current_sdk = SDK_SIZES.read_text() if SDK_SIZES.exists() else ""
    if current == want and current_sdk == want_sdk:
        return 0
    if args.check:
        print("fal-app/models.json or prices/size_variants.json differ from rates.json; run prices/sync_prices.py",
              file=sys.stderr)
        return 1
    MODELS.write_text(want)
    SDK_SIZES.write_text(want_sdk)
    return 0


if __name__ == "__main__":
    sys.exit(main())
