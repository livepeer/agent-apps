#!/usr/bin/env python3
"""Keep caps.json in step with fal's prices and request schemas (owner rule: never underpay a host, never
overcharge a user).

    FAL_KEY=... python prices/fal_sync.py --dry-run --report report.md            # report only, write nothing
    FAL_KEY=... python prices/fal_sync.py --report report.md --summary sync.json  # rewrite and regenerate

For every active cap in caps.json it reads, from fal:
  - the list price: GET https://api.fal.ai/v1/models/pricing?endpoint_id=... (50 ids a call, `Authorization: Key`);
  - the request schema: https://fal.ai/api/openapi/queue/openapi.json?endpoint_id=... (public), pruned exactly as
    prices/add_cap.py prunes it.

Prices. inputs/fal-pricing.json keeps the price fal last answered for each endpoint (`seen`). When fal's price for an
endpoint changes from the one seen, every fal-derived amount of the cap moves by fal's own ratio (new / old): the
per-unit cost, each tier rate, and the smallest and default call (by the change in the unit cost times their
quantity, so fixed fees and surcharges stay as they are). Amounts are rounded UP to the micro-dollar, so a rounding
never leaves a host below fal's cost. The ratio works whatever fal calls its unit and however our tiers split it.

An endpoint fal prices for the first time (no `seen` entry) is a baseline: when fal's unit is ours, the cap has no
tier table and its cost basis is fal's published price, the cap is set to fal's price; otherwise the difference is
listed for review and nothing is rewritten. Caps under `hold` in inputs/fal-pricing.json are reported, never
rewritten (a deliberate price that is not fal's list price).

Schemas. A pruned schema that differs from inputs/fal-input-schemas.json replaces it.

fal answers 404 (or no price) for an endpoint: the cap gets a "retire?" note; nothing is rewritten.

After rewriting, the generators run in CI's order (caps.py, build_rates.py, sync_prices.py, build_schemas.py,
build_manifest.py, check_quotes.py --generate-sample, route_table.py). A generator that fails is named in the report
(and the PR's CI fails), so a person finishes the change.

--summary writes a JSON summary the workflow reads: changed, urgent (a host would be underpaid until this merges),
retire, review, fingerprint (the sha256 of every rewritten file, so the same drift is one PR).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import add_cap  # noqa: E402
import caps as caps_mod  # noqa: E402

CAPS = caps_mod.CAPS
FAL_INPUT = HERE / "inputs" / "fal-input-schemas.json"
FAL_PRICING = HERE / "inputs" / "fal-pricing.json"
PRICING_URL = "https://api.fal.ai/v1/models/pricing"
BATCH = 50  # fal's limit of endpoint ids per pricing call
MAX_PAGES = 20
EPS = 1e-9
# The Agent charges cost x (1 + AGENT_PRICE_MARKUP); simple-infra Pulumi.{staging,prod}.yaml set LAC_PRICE_MARKUP
# 0.0476 on both stacks. Only the report uses it (the user price column).
DEFAULT_MARKUP = 0.0476

# fal's unit name -> (our unit, how many of our units one fal unit is). Anything else is not compared directly.
FAL_UNITS = {
    "image": ("image", 1.0),
    "images": ("image", 1.0),
    "second": ("second", 1.0),
    "seconds": ("second", 1.0),
    "video seconds": ("second", 1.0),
    "megapixel": ("megapixel", 1.0),
    "megapixels": ("megapixel", 1.0),
    "video": ("video", 1.0),
    "videos": ("video", 1.0),
    "mesh": ("mesh", 1.0),
    "request": ("call", 1.0),
    "requests": ("call", 1.0),
    "call": ("call", 1.0),
    "1k characters": ("1000_characters", 1.0),
    "1000 characters": ("1000_characters", 1.0),
    "character": ("1000_characters", 1000.0),
    "characters": ("1000_characters", 1000.0),
    "1k tokens": ("1000_tokens", 1.0),
    "1000 tokens": ("1000_tokens", 1.0),
    "1m tokens": ("1000_tokens", 0.001),
    "minute": ("second", 1 / 60),
    "minutes": ("second", 1 / 60),
}

PriceFetcher = Callable[[list[str]], tuple[dict[str, dict], list[str]]]
SchemaFetcher = Callable[[str], tuple[int, dict | None]]


class FalError(RuntimeError):
    """fal's pricing API could not be read at all (auth, outage): nothing can be compared."""


# ---------------------------------------------------------------------------------------------------- fal clients
def _get_json(url: str, headers: dict, timeout: int = 30) -> tuple[int, dict | None]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "agent-apps-fal-sync",
                                                   **headers})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as res:  # noqa: S310 (fixed https hosts)
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read() or b"null")
        except ValueError:
            body = None
        return err.code, body


def http_prices(key: str) -> PriceFetcher:
    """A fetcher for fal's pricing API: returns ({endpoint: price row}, [endpoints fal does not know])."""

    def page(ids: list[str], cursor: str | None) -> tuple[int, dict | None]:
        query = [("endpoint_id", e) for e in ids] + ([("cursor", cursor)] if cursor else [])
        return _get_json(f"{PRICING_URL}?{urllib.parse.urlencode(query)}", {"Authorization": f"Key {key}"})

    def fetch(ids: list[str]) -> tuple[dict[str, dict], list[str]]:
        found: dict[str, dict] = {}
        cursor = None
        for _ in range(MAX_PAGES):
            status, body = page(ids, cursor)
            if status in (400, 404) and len(ids) > 1:
                # One unknown id may fail the batch: ask one at a time so the rest are still priced.
                missing: list[str] = []
                for one in ids:
                    got, gone = fetch([one])
                    found.update(got)
                    missing += gone
                return found, missing
            if status == 404:
                return found, list(ids)
            if status != 200 or not isinstance(body, dict):
                detail = ((body or {}).get("error") or {}).get("type") if isinstance(body, dict) else None
                raise FalError(f"fal pricing API answered HTTP {status}" + (f" ({detail})" if detail else ""))
            for row in body.get("prices") or []:
                if isinstance(row, dict) and row.get("endpoint_id") in ids:
                    found[row["endpoint_id"]] = {"unit_price": float(row["unit_price"]), "unit": str(row["unit"]),
                                                 "currency": str(row.get("currency", "USD"))}
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                break
        return found, [e for e in ids if e not in found]

    return fetch


def http_schema(endpoint: str) -> tuple[int, dict | None]:
    return _get_json(add_cap.OPENAPI.format(urllib.parse.quote(endpoint, safe="/")), {})


# ---------------------------------------------------------------------------------------------------- arithmetic
def ceil_usd(x: float) -> float:
    """Round up to the micro-dollar (after removing float noise), so a rounding never underpays a host."""
    return math.ceil(round(x * 1e6, 3)) / 1e6


def same(a: float, b: float) -> bool:
    return abs(a - b) <= EPS * max(1.0, abs(a), abs(b))


def normalized(price: dict) -> tuple[str, float] | None:
    """fal's price as (our unit, USD per our unit), or None when fal's unit is not one of ours."""
    unit = FAL_UNITS.get(price["unit"].strip().lower())
    if unit is None or price.get("currency", "USD").upper() != "USD":
        return None
    return unit[0], price["unit_price"] / unit[1]


def scale_cost(row: dict, ratio: float | None = None, unit_usd: float | None = None) -> dict:
    """The row with its fal-derived amounts moved: by `ratio`, or to `unit_usd` per unit. Returns a new row."""
    row = json.loads(json.dumps(row))
    cost = row["cost"]
    old_unit = cost["unit_usd"]
    tiers = (row.get("tiers") or {}).get("tiers")
    if ratio is None:
        ratio = unit_usd / old_unit if old_unit else None
        if ratio is None:
            raise ValueError("cannot scale a cap whose unit cost is 0")
    if tiers:
        for name, rate in tiers.items():
            tiers[name] = ceil_usd(rate * ratio)
        new_unit = tiers.get(cost.get("tier"), ceil_usd(old_unit * ratio))
    else:
        new_unit = ceil_usd(unit_usd) if unit_usd is not None else ceil_usd(old_unit * ratio)
    delta = new_unit - old_unit
    cost["unit_usd"] = new_unit
    cost["per_call_usd"] = ceil_usd(max(0.0, cost["per_call_usd"] + delta * cost["min_quantity"]))
    cost["default_per_call_usd"] = ceil_usd(max(0.0, cost["default_per_call_usd"] + delta * cost["default_quantity"]))
    return row


# ---------------------------------------------------------------------------------------------------- the check
@dataclasses.dataclass
class Finding:
    cap: str
    endpoint: str
    kind: str  # price | baseline | review | retire | schema | held | info
    fal_old: dict | None = None
    fal_new: dict | None = None
    cost_old: dict | None = None
    cost_new: dict | None = None
    note: str = ""

    @property
    def urgent(self) -> bool:
        """fal now costs more than we pay a host for this cap, until the change merges."""
        if self.kind in ("price", "baseline") and self.cost_old and self.cost_new:
            return self.cost_new["unit_usd"] > self.cost_old["unit_usd"] + EPS
        return self.kind == "review" and "underpaid" in self.note


def active_caps(doc: dict) -> dict[str, dict]:
    return {c: r for c, r in doc["caps"].items() if r.get("status") == "active" and r.get("fal", {}).get("model_id")}


def check_prices(caps: dict[str, dict], seen: dict, hold: dict, fal: dict[str, dict], missing: list[str]
                 ) -> tuple[dict[str, dict], list[Finding]]:
    """(new caps rows for the caps that change, findings). Pure: no I/O."""
    rows, out = {}, []
    for cap, row in sorted(caps.items()):
        endpoint = row["fal"]["model_id"]
        if endpoint in missing:
            out.append(Finding(cap, endpoint, "retire", fal_old=seen.get(endpoint),
                               note="fal has no price for this endpoint (404 or not listed): retire?"))
            continue
        new = fal.get(endpoint)
        if new is None:
            continue
        old = seen.get(endpoint)
        cost = row.get("cost")
        if cost is None:  # unpriced: fal's price is information only
            out.append(Finding(cap, endpoint, "info", old, new, note=f"unpriced cap: {row.get('unpriced', '')}"))
            continue
        if old is not None and same(old["unit_price"], new["unit_price"]) and old["unit"] == new["unit"]:
            continue
        if cap in hold:
            out.append(Finding(cap, endpoint, "held", old, new, cost, note=f"held: {hold[cap]}"))
            continue
        if old is not None:
            if old["unit"] != new["unit"] or old.get("currency") != new.get("currency") or old["unit_price"] <= 0:
                out.append(Finding(cap, endpoint, "review", old, new, cost,
                                   note=f"fal changed the unit ({old['unit']} -> {new['unit']}): set the cost by hand"))
                continue
            changed = scale_cost(row, ratio=new["unit_price"] / old["unit_price"])
            rows[cap] = changed
            out.append(Finding(cap, endpoint, "price", old, new, cost, changed["cost"]))
            continue
        # First sighting: a baseline.
        norm = normalized(new)
        plain = not row.get("tiers") and str(cost.get("cost_basis", "")).startswith("provider_published")
        if norm and norm[0] == cost["unit"] and plain:
            if same(norm[1], cost["unit_usd"]):
                continue
            changed = scale_cost(row, unit_usd=norm[1])
            rows[cap] = changed
            out.append(Finding(cap, endpoint, "baseline", None, new, cost, changed["cost"],
                               note="first price read from fal; set to fal's list price"))
            continue
        if norm and norm[0] == cost["unit"]:
            rates = list(((row.get("tiers") or {}).get("tiers") or {}).values()) or [cost["unit_usd"]]
            if any(same(norm[1], r) for r in rates):
                continue
            note = (f"fal lists ${norm[1]:g}/{norm[0]}; our rates are {', '.join(f'${r:g}' for r in rates)}"
                    f" ({cost.get('cost_basis')})")
            if norm[1] > max(rates) + EPS:
                note += "; host underpaid if fal's base price applies"
            out.append(Finding(cap, endpoint, "review", None, new, cost, note=note))
            continue
        out.append(Finding(cap, endpoint, "review", None, new, cost,
                           note=f"fal bills per '{new['unit']}', we bill per {cost['unit']}: compare by hand once; "
                                "later changes then move by fal's ratio"))
    return rows, out


def check_schemas(caps: dict[str, dict], stored: dict, fetch: SchemaFetcher, priced: set[str] | None = None,
                  workers: int = 6) -> tuple[dict[str, dict], list[Finding]]:
    """(new pruned schema per cap that changed, findings)."""
    todo = sorted(caps.items())
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda item: fetch(item[1]["fal"]["model_id"]), todo))
    new, out = {}, []
    for (cap, row), (status, doc) in zip(todo, results):
        endpoint = row["fal"]["model_id"]
        if status == 404:
            # A 404 here alone may mean only that fal does not publish this endpoint's schema; the pricing API is
            # the check that fal still sells it (`priced`: None when prices were not read).
            if priced is None or row["fal"]["model_id"] not in priced:
                why = "fal's OpenAPI answers 404" + ("" if priced is None else " and fal lists no price")
                out.append(Finding(cap, endpoint, "retire", note=f"{why}: retire?"))
            else:
                out.append(Finding(cap, endpoint, "info", note="fal publishes no schema (404) but still prices it; kept"))
            continue
        if status != 200 or not isinstance(doc, dict):
            out.append(Finding(cap, endpoint, "info", note=f"schema not read (HTTP {status}); kept as is"))
            continue
        try:
            pruned = add_cap.prune(doc, endpoint)
        except SystemExit as err:
            out.append(Finding(cap, endpoint, "info", note=f"schema not read ({err}); kept as is"))
            continue
        if cap not in stored:
            # A first schema can change how a cap is priced (exception or sized): a person adds it with
            # prices/add_cap.py --refresh-schema, never this job.
            out.append(Finding(cap, endpoint, "info", note="fal now publishes a schema we do not store; add it with "
                               f"`python prices/add_cap.py {cap} {endpoint} --refresh-schema`"))
            continue
        if stored[cap] != pruned:
            new[cap] = pruned
            out.append(Finding(cap, endpoint, "schema", note=schema_diff(stored.get(cap), pruned)))
    return new, out


def schema_diff(old: dict | None, new: dict) -> str:
    if old is None:
        return "new schema"
    parts = []
    of, nf = old.get("fields", {}), new.get("fields", {})
    if added := sorted(set(nf) - set(of)):
        parts.append("added " + ", ".join(added))
    if removed := sorted(set(of) - set(nf)):
        parts.append("removed " + ", ".join(removed))
    if changed := sorted(k for k in set(of) & set(nf) if of[k] != nf[k]):
        parts.append("changed " + ", ".join(changed))
    if old.get("required") != new.get("required"):
        parts.append(f"required {old.get('required')} -> {new.get('required')}")
    if old.get("endpoint") != new.get("endpoint"):
        parts.append(f"endpoint {old.get('endpoint')} -> {new.get('endpoint')}")
    return "; ".join(parts) or "changed"


# ---------------------------------------------------------------------------------------------------- report
def _money(x: float | None) -> str:
    return "—" if x is None else f"${x:.6f}".rstrip("0").rstrip(".")


def _pct(a: float, b: float) -> str:
    return "" if not a else f" ({(b - a) / a * 100:+.1f}%)"


def report(findings: list[Finding], markup: float, dry_run: bool, generator_error: str | None) -> str:
    urgent = [f for f in findings if f.urgent]
    lines = ["## fal price and schema sync", ""]
    lines.append("**Dry run: nothing was written.**" if dry_run else
                 "Never auto-merged. Merging this releases agent-apps; the fleet uses it only after the simple-infra "
                 "lock bump, which deploys staging.")
    lines.append("")
    if urgent:
        lines += ["### host underpaid: urgent", "",
                  "fal now charges more than these caps pay a host. Until this merges and reaches prod, each job "
                  "runs below fal's cost:", ""]
        lines += [f"- `{f.cap}` ({f.endpoint})" for f in urgent] + [""]
    if generator_error:
        lines += ["### generator or test failed", "", "```", generator_error.strip()[-3000:], "```", "",
                  "The inputs were rewritten but a generator or price test refused them; finish the change by hand "
                  "on this branch (CI fails until then).", ""]
    priced = [f for f in findings if f.kind in ("price", "baseline")]
    if priced:
        lines += ["### Price changes", "",
                  f"User price = cost × (1 + {markup:g}) (AGENT_PRICE_MARKUP).", "",
                  "| cap | fal old → new | our unit cost | default call cost | default user price | effect |",
                  "|---|---|---|---|---|---|"]
        for f in priced:
            fo = f"{_money(f.fal_old['unit_price'])}/{f.fal_old['unit']}" if f.fal_old else "(first read)"
            fn = f"{_money(f.fal_new['unit_price'])}/{f.fal_new['unit']}"
            uo, un = f.cost_old["unit_usd"], f.cost_new["unit_usd"]
            do, dn = f.cost_old["default_per_call_usd"], f.cost_new["default_per_call_usd"]
            effect = "**host underpaid: urgent**" if f.urgent else "users overcharged until merged"
            lines.append(f"| `{f.cap}` | {fo} → {fn} | {_money(uo)} → {_money(un)}/{f.cost_new['unit']} | "
                         f"{_money(do)} → {_money(dn)} | {_money(do * (1 + markup))} → {_money(dn * (1 + markup))}"
                         f"{_pct(do, dn)} | {effect} |")
        lines.append("")
    for kind, title in (("review", "Needs a person"), ("held", "Held (reported, not rewritten)"),
                        ("retire", "retire?"), ("schema", "Schema changes"), ("info", "Notes")):
        group = [f for f in findings if f.kind == kind]
        if not group:
            continue
        lines += [f"### {title}", ""]
        for f in group:
            fal = f" — fal {_money(f.fal_new['unit_price'])}/{f.fal_new['unit']}" if f.fal_new else ""
            lines.append(f"- `{f.cap}` ({f.endpoint}){fal}: {f.note}")
        lines.append("")
    if not findings:
        lines += ["No drift: every active cap matches fal's price and schema.", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------- run
GENERATORS = (
    ["prices/caps.py"],
    ["prices/build_rates.py"],
    ["prices/sync_prices.py"],
    ["prices/build_schemas.py"],
    ["prices/build_manifest.py"],
    ["prices/check_quotes.py", "--generate-sample"],
    ["runtime-app/route-table/route_table.py"],
)


def regenerate() -> str | None:
    """Run the generators in CI's order, then the price tests; the failing step's output, or None."""
    for cmd in (*GENERATORS, ["-m", "pytest", "prices", "runtime-app/route-table", "-q", "-p", "no:cacheprovider"]):
        res = subprocess.run([sys.executable, *cmd], cwd=ROOT, capture_output=True, text=True, check=False)
        if res.returncode:
            return f"$ python {' '.join(cmd)}\n{res.stdout}{res.stderr}"
    return None


def _dump(doc: object) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def load_pricing() -> dict:
    if FAL_PRICING.exists():
        return json.loads(FAL_PRICING.read_text())
    return {"_what": "The price fal's pricing API last answered per endpoint (`seen`), written by prices/fal_sync.py: "
                     "a change from it moves the cap by fal's ratio. `hold`: cap -> why its price is deliberately "
                     "not fal's list price (reported, never rewritten).",
            "hold": {}, "seen": {}}


def run(args: argparse.Namespace, prices: PriceFetcher | None, schema: SchemaFetcher) -> dict:
    doc = json.loads(CAPS.read_text())
    caps = active_caps(doc)
    pricing = load_pricing()
    fal_input = json.loads(FAL_INPUT.read_text())
    findings: list[Finding] = []
    new_rows: dict[str, dict] = {}
    fal: dict[str, dict] = {}
    missing: list[str] = []
    if prices is not None:
        endpoints = sorted({r["fal"]["model_id"] for r in caps.values()})
        for i in range(0, len(endpoints), BATCH):
            got, gone = prices(endpoints[i:i + BATCH])
            fal.update(got)
            missing += gone
        new_rows, found = check_prices(caps, pricing["seen"], pricing.get("hold", {}), fal, missing)
        findings += found
    else:
        findings.append(Finding("*", "*", "info", note="no FAL_KEY: prices were not checked, only schemas"))
    new_schemas, found = check_schemas(caps, fal_input["caps"], schema, set(fal) if prices else None) if not args.skip_schemas else ({}, [])
    findings += found

    before = {p: p.read_bytes() for p in tracked_files() if p.exists()}
    generator_error = None
    if not args.dry_run:
        if new_rows:
            doc["caps"].update(new_rows)
            CAPS.write_text(json.dumps(doc, indent=2) + "\n")
        if new_schemas:
            fal_input["caps"].update(new_schemas)
            fal_input["caps"] = dict(sorted(fal_input["caps"].items()))
            fal_input["capability_count"] = len(fal_input["caps"])
            FAL_INPUT.write_text(_dump(fal_input))
        if fal:
            pricing["seen"] = dict(sorted({**pricing["seen"], **fal}.items()))
            if not FAL_PRICING.exists() or json.loads(FAL_PRICING.read_text()) != pricing:
                FAL_PRICING.write_text(_dump(pricing))
        if new_rows or new_schemas:
            generator_error = regenerate()
    changed = sorted(str(p.relative_to(ROOT)) for p in tracked_files()
                     if (p.read_bytes() if p.exists() else b"") != before.get(p, b""))
    fingerprint = hashlib.sha256(b"".join(
        rel.encode() + b"\0" + (ROOT / rel).read_bytes() for rel in changed)).hexdigest() if changed else ""
    text = report(findings, args.markup, args.dry_run, generator_error)
    summary = {
        "changed": bool(changed),
        "files": changed,
        "fingerprint": fingerprint,
        "urgent": sorted(f.cap for f in findings if f.urgent),
        "retire": sorted({f.cap for f in findings if f.kind == "retire"}),
        "review": sorted(f.cap for f in findings if f.kind == "review"),
        "price_changes": sorted(f.cap for f in findings if f.kind in ("price", "baseline")),
        "schema_changes": sorted(f.cap for f in findings if f.kind == "schema"),
        "generator_error": bool(generator_error),
    }
    if args.report:
        pathlib.Path(args.report).write_text(text)
    else:
        print(text)
    if args.summary:
        pathlib.Path(args.summary).write_text(_dump(summary))
    return summary


def tracked_files() -> list[pathlib.Path]:
    """Every file this run or the generators may write (what a sync PR may contain)."""
    out = [CAPS, FAL_INPUT, FAL_PRICING, ROOT / "fal-app" / "models.json"]
    out += sorted(p for p in HERE.glob("*.json"))
    out += sorted(p for p in (HERE / "inputs").glob("*.json"))
    out += sorted(p for p in (ROOT / "runtime-app" / "route-table").glob("*") if p.is_file())
    return sorted(set(out))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    parser.add_argument("--report", help="write the markdown report here (default: stdout)")
    parser.add_argument("--summary", help="write the JSON summary here")
    parser.add_argument("--markup", type=float, default=float(os.environ.get("AGENT_PRICE_MARKUP", DEFAULT_MARKUP)))
    parser.add_argument("--skip-schemas", action="store_true", help="check prices only")
    args = parser.parse_args(argv)
    key = os.environ.get("FAL_KEY", "").strip()
    try:
        run(args, http_prices(key) if key else None, http_schema)
    except FalError as err:
        print(f"fal_sync: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
