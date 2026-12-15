#!/usr/bin/env python3
"""Check sdk-service's POST /quote against the cost function of this release (LPA-850 staging scorecard).

    python prices/check_quotes.py --sdk https://sdk.example --sample prices/inputs/scorecard-sample.json
    python prices/check_quotes.py --offline --sample prices/inputs/scorecard-sample.json

For each sample item ({"capability", "params", optional "expect": "unoffered"}) the local cost is worked out the
way sdk-service's `_size_cost` does it, on prices/size_variants.json with prices/size_variants.py:
fal_arguments, then inject_defaults, then request_cost(limits=False); when the size needs an input's length,
which this script does not measure, bound_cost (how = "bound"). A capability that is not size-priced here (a
tool, or a fal model listed as an exception) costs its listed per-call price (how = "listed"). A tier the table
does not rate is not offered (reason tier_unpriced).

Online, the items are POSTed to <sdk>/quote ({"items": [{"capability", "params"}]}, at most 50 per request) and it
fails (exit 1) when:
  - a rated item's cost_usd differs from the local cost by more than 1e-6;
  - an item the local table rates comes back offered: false;
  - an item the local table does not offer (or the sample marks expect=unoffered) comes back offered: true;
  - the sample's expectation disagrees with the local table (the sample is stale).
A listed price that differs is a warning only, unless --strict-listed: until simple-infra reads the tool list
from this release (LPA-850 PR 3), the SDK's tool prices come from its own copy.
--offline prints the local costs only (no network), and still fails on a stale sample.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import size_variants as sv  # noqa: E402

TABLE = HERE / "size_variants.json"
MODELS = HERE.parent / "fal-app" / "models.json"
TOOLS = HERE.parent / "tool-app" / "capabilities.ffmpeg.json"
TOLERANCE_USD = 1e-6
MAX_ITEMS = 50
CATALOG_ARGS = ("default_args", "extra_args", "source_key", "source_is_list")


def load_tables(table=TABLE, models=MODELS, tools=TOOLS) -> dict:
    load = lambda p: json.loads(pathlib.Path(p).read_text())  # noqa: E731
    listed = {cap: float(e.get("price") or 0.0) for cap, e in load(models)["models"].items()}
    for row in load(tools):
        if row.get("kind", "tool") == "tool":
            listed[row["name"]] = float(row.get("price_usd") or 0.0)
    return {"sized": load(table)["models"], "listed": listed}


def local_quote(item: dict, tables: dict) -> dict:
    """One /quote answer for `item`, worked out here: the same fields the SDK returns."""
    cap, params = item.get("capability"), item.get("params") or {}
    entry = tables["sized"].get(cap)
    if entry is None or entry["size"].get("exception"):
        if cap not in tables["listed"]:
            return {"capability": cap, "offered": False, "reason": "unknown_capability"}
        return {"capability": cap, "offered": True, "cost_usd": tables["listed"][cap], "quantity": None,
                "tier": None, "how": "listed"}
    if not isinstance(params, dict):
        return {"capability": cap, "offered": False, "reason": "invalid_params"}
    size = entry["size"]
    meta = {k: entry.get(k) for k in CATALOG_ARGS}
    raw = sv.fal_arguments(meta, params)
    args = sv.inject_defaults(size, raw)
    tier_param = ((size.get("cost") or {}).get("tier") or {}).get("param")
    tier = args.get(tier_param) if tier_param else None
    names = sv.needs_measuring(size, args)
    cost, quantity, reason = sv.request_cost(size, args, None, limits=False)
    if reason == sv.UNPRICED:
        return {"capability": cap, "offered": False, "reason": "tier_unpriced"}
    how = "read"
    if reason == sv.UNKNOWN and names:
        cost, quantity, reason, how = sv.bound_cost(size, args), size.get("max"), None, "bound"
        if cost is None:
            reason = sv.UNKNOWN
    if reason is not None:
        return {"capability": cap, "offered": False, "reason": "invalid_params", "detail": reason}
    return {"capability": cap, "offered": True, "cost_usd": cost, "quantity": quantity,
            "tier": tier if tier is None or isinstance(tier, str) else json.dumps(tier), "how": how}


def compare(item: dict, local: dict, remote: dict | None, *, strict_listed: bool) -> tuple[list[str], list[str]]:
    """(failures, warnings) for one item. `remote` None: offline, only the sample is checked against the table."""
    failures, warnings = [], []
    cap = item.get("capability")
    expect_offered = item.get("expect") != "unoffered"
    if expect_offered != local["offered"]:
        failures.append(f"{cap}: the sample expects offered={expect_offered} but this table says "
                        f"offered={local['offered']} ({local.get('reason') or local.get('how')}); update the sample")
    if remote is None:
        return failures, warnings
    if remote.get("capability") != cap:
        failures.append(f"{cap}: the SDK answered for {remote.get('capability')!r}")
        return failures, warnings
    if local["offered"] and not remote.get("offered"):
        failures.append(f"{cap}: rated here (${local['cost_usd']:.6f}) but the SDK says offered: false "
                        f"({remote.get('reason')})")
    elif not local["offered"] and remote.get("offered"):
        failures.append(f"{cap}: not offered here ({local['reason']}) but the SDK quotes ${remote.get('cost_usd')}")
    elif local["offered"]:
        got = remote.get("cost_usd")
        if not isinstance(got, (int, float)) or isinstance(got, bool) or abs(got - local["cost_usd"]) > TOLERANCE_USD:
            message = (f"{cap}: the SDK quotes {got!r} ({remote.get('how')}), this release costs it "
                       f"${local['cost_usd']:.6f} ({local['how']})")
            (failures if local["how"] != "listed" or strict_listed else warnings).append(message)
    return failures, warnings


def post_quotes(sdk: str, items: list[dict], bearer: str | None = None, timeout: float = 30.0) -> list[dict]:
    out: list[dict] = []
    for start in range(0, len(items), MAX_ITEMS):
        chunk = [{"capability": i["capability"], "params": i.get("params") or {}} for i in items[start:start + MAX_ITEMS]]
        request = urllib.request.Request(
            sdk.rstrip("/") + "/quote", data=json.dumps({"items": chunk}).encode(), method="POST",
            headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {bearer}"} if bearer else {})},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - an operator-given URL
            body = json.loads(response.read())
        answers = body.get("items")
        if not isinstance(answers, list) or len(answers) != len(chunk):
            raise SystemExit(f"/quote answered {len(answers or [])} items for {len(chunk)}")
        if start == 0:
            print(f"sdk release: {body.get('release')}")
        out.extend(answers)
    return out


def run(sample: dict, tables: dict, remote: list[dict] | None, *, strict_listed: bool = False,
        out=sys.stdout) -> int:
    items = sample["items"]
    failures, warnings = [], []
    for index, item in enumerate(items):
        local = local_quote(item, tables)
        answer = None if remote is None else remote[index]
        f, w = compare(item, local, answer, strict_listed=strict_listed)
        failures += f
        warnings += w
        row = {"capability": item["capability"], "params": item.get("params"), "local": local}
        if answer is not None:
            row["sdk"] = answer
        row["result"] = "FAIL" if f else ("WARN" if w else "ok")
        print(json.dumps(row, sort_keys=True), file=out)
    for message in warnings:
        print(f"WARN {message}", file=out)
    for message in failures:
        print(f"FAIL {message}", file=out)
    mode = "offline" if remote is None else "online"
    print(f"{mode}: {len(items)} items, {len(failures)} failed, {len(warnings)} warnings", file=out)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sample", type=pathlib.Path, default=HERE / "inputs" / "scorecard-sample.json")
    parser.add_argument("--sdk", help="sdk-service base URL, e.g. https://sdk.staging.example")
    parser.add_argument("--offline", action="store_true", help="print the local costs only; no network")
    parser.add_argument("--strict-listed", action="store_true", help="fail, not warn, on a listed-price difference")
    parser.add_argument("--bearer-env", help="name of an env var holding a bearer token for the SDK, if it needs one")
    args = parser.parse_args(argv)
    if not args.offline and not args.sdk:
        parser.error("give --sdk <url>, or --offline")
    sample = json.loads(args.sample.read_text())
    tables = load_tables()
    remote = None
    if not args.offline:
        bearer = os.environ.get(args.bearer_env, "") if args.bearer_env else None
        remote = post_quotes(args.sdk, sample["items"], bearer or None)
    return run(sample, tables, remote, strict_listed=args.strict_listed)


if __name__ == "__main__":
    sys.exit(main())
