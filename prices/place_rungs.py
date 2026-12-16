#!/usr/bin/env python3
"""Place each fal model's apps from 30 days of real jobs (LPA-819 plan v5, design item 7); write inputs/rungs-v5.json.

    python prices/place_rungs.py --traffic <30-day histogram.json> --existing <main's rates.json> [--check]

The histogram is NOT committed: it is a list of {cap, args (size arguments only), cost (fal's cost), n}. Only the
result is: inputs/rungs-v5.json, which build_rates.py reads and checks against the cost function. `--existing` is
the rates.json of the agent-apps release hosts run today (git show 47b133b:prices/rates.json), whose variant names
are kept where a rung keeps the same job.

Placement, greedy, as plan v5:
  - every offered, priced model starts with one app, priced at its biggest allowed job (at most MAX_APP_USD);
  - a model with no traffic keeps main's base price where it covers its default request (else the default
    request's cost) and gets its top as a variant;
  - then each step adds the one rung, over all models, that cuts the 30-day overpay most, until the host registers
    MAX_APPS_PER_HOST apps. Overpay = sum of n x (price of the cheapest app whose price covers the job - its cost);
    any app whose price covers a job may run it (sdk-service routes by cost, fal-app's guard checks cost against
    price), and a job above its tier's max is refused, not paid;
  - candidate rungs are the jobs in the histogram (re-priced by the cost function; where the size can only be
    measured, the cheapest allowed job that covers the recorded cost) and each model's default request;
  - a model's cheapest app is its base app; the others are variants.
Names: a variant keeps its existing name (or its phase-1 name, inputs/phase1-variants.json) when the rung keeps the
same job. A new rung is named by its job (tier, size,
unit: `1080p5s`, `5000c`), which can only ever mean that job; a rung with no such name is named by its price and never
takes a name already given for this model (runtime-app/route-table/pinned.json). So a dropped name is never reused for
another size.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import json
import math
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import size_variants as sv  # noqa: E402

PINNED = HERE.parent / "runtime-app" / "route-table" / "pinned.json"


def _size_args(rec: dict, args: dict) -> dict:
    """The arguments that decide a job's price once its quantity is known: tier, options, items, count."""
    cost, rule = rec["cost"], rec["rule"]
    keep = {o["param"] for o in cost.get("options") or []}
    if cost.get("tier"):
        keep.add(cost["tier"]["param"])
    if cost.get("per_item"):
        keep.add(cost["per_item"]["param"])
    if rule["kind"] in ("count", "megapixels") or rule.get("per_count"):
        keep.add(rule.get("count_param", "num_images"))
    out = {k: v for k, v in args.items() if k in keep}
    item = cost.get("per_item")
    if item and isinstance(out.get(item["param"]), list):
        out[item["param"]] = ["x"] * len(out[item["param"]])
    return out


def _same_job(rec: dict, a: dict, b: dict) -> bool:
    size = br._size(rec)
    return (abs(float(a["quantity"]) - float(b["quantity"])) <= sv.EPSILON
            and sv.inject_defaults(size, a["args"]) == sv.inject_defaults(size, b["args"]))


def _price_of(rec: dict, job: dict) -> float | None:
    c, _, reason = sv.request_cost(br._size(rec), dict(job["args"]), quantity=float(job["quantity"]))
    return None if reason else br._price(c)


class Model:
    def __init__(self, cap: str, rec: dict, entry: dict, rows: list):
        self.cap, self.rec, self.entry = cap, rec, entry
        size = br._size(rec)
        top_cost, q, args = br._biggest_job(rec)
        self.top = {"price": br._price(top_cost), "job": {"quantity": q, "args": args}}
        grid: dict[float, dict] = {}
        for c, q, a in br._jobs(rec):
            p = br._price(c)
            if p not in grid or (len(a), q) < (len(grid[p]["args"]), grid[p]["quantity"]):
                grid[p] = {"quantity": q, "args": a}
        self.grid_prices = sorted(grid)
        self.grid = grid
        self.jobs: list[tuple[float, int]] = []  # (cost, n) of each allowed job in the histogram
        self.refused = 0
        self.candidates: dict[float, dict] = {}
        for r in rows:
            args = sv.fal_arguments(entry, r["args"])
            c, q, reason = sv.request_cost(size, args)
            if reason == sv.ABOVE_MAX or r["cost"] > self.top["price"] + sv.EPSILON:
                self.refused += r["n"]
                continue
            cost = float(r["cost"])
            self.jobs.append((cost, r["n"]))
            job = None
            if reason is None:
                job = {"quantity": q, "args": _size_args(rec, sv.inject_defaults(size, args))}
                if _price_of(rec, job) is None:
                    job = None
            if job is None:  # the size is measured upstream: the cheapest allowed job that covers the cost
                i = bisect.bisect_left(self.grid_prices, br._price(cost) - sv.EPSILON)
                if i == len(self.grid_prices):
                    continue
                job = grid[self.grid_prices[i]]
            self.candidates.setdefault(_price_of(rec, job), job)
        c, q, reason = sv.request_cost(size, {})
        self.default = {"quantity": q, "args": {}, "cost": c} if reason is None else None
        if self.default:
            self.candidates.setdefault(br._price(c), {"quantity": q, "args": {}})
        self.candidates.pop(self.top["price"], None)
        self.prices = [self.top["price"]]

    def overpay(self, prices=None) -> float:
        ps = sorted(prices or self.prices)
        total = 0.0
        for cost, n in self.jobs:
            i = bisect.bisect_left(ps, cost - sv.EPSILON)
            total += n * (ps[i] - cost) if i < len(ps) else 0.0
        return total

    def best_step(self) -> tuple[float, float | None]:
        now = self.overpay()
        best, choice = 0.0, None
        for p in self.candidates:
            if p in self.prices:
                continue
            gain = now - self.overpay(self.prices + [p])
            if gain > best + 1e-12:
                best, choice = gain, p
        return best, choice


def _phase1_apps(rec: dict, names: list) -> list[dict]:
    """The phase-1 names of a model (inputs/phase1-variants.json, live since 2026-12-10), each at the job its label
    names; a rung at that job keeps the name and its phase-1 max."""
    out = []
    for v in names:
        args = dict(v.get("tier") or {})
        q = float(v["max"])
        if rec["rule"]["kind"] == "count":
            args["num_images"] = int(q)
        out.append({"label": v["label"], "quantity": q, "args": args, "phase1_max": q})
    return out


def place(models: dict, recs: dict, traffic: list, existing: dict, pinned: dict,
          phase1: dict, previous: dict) -> tuple[dict, dict]:
    offered = br.offered_caps(models, recs)
    rows = collections.defaultdict(list)
    for r in traffic:
        if r.get("cost"):
            rows[r["cap"]].append(r)
    m = {cap: Model(cap, recs[cap], models["models"][cap], rows.get(cap, [])) for cap in offered}
    plan: dict[str, dict] = {}
    count = sum(1 for e in models["models"].values() if e.get("capacity") != 0)  # one base app per active model
    for cap, x in m.items():
        if x.jobs:
            continue
        main = float(recs[cap]["base"]["price"])
        if x.default and not sv.covers(main, x.default["cost"]):
            base = {"price": br._price(x.default["cost"]), "job": {k: x.default[k] for k in ("quantity", "args")},
                    "why": "no traffic in 30 days: the default request (main's price does not cover it)"}
        else:
            base = {"price": main, "why": "no traffic in 30 days: main's price"}
        variants = [x.top] if x.top["price"] > base["price"] + sv.EPSILON else []
        plan[cap] = {"base": base, "variants": variants}
        count += len(variants)
    busy = {cap: x for cap, x in m.items() if x.jobs}
    steps = []
    while count < br.MAX_APPS_PER_HOST:
        gain, cap, price = _best(busy)
        if price is None:
            break
        busy[cap].prices.append(price)
        steps.append((cap, price, gain))
        count += 1
    for cap, x in busy.items():
        ps = sorted(x.prices)
        jobs = {**{p: x.candidates[p] for p in ps if p in x.candidates}, x.top["price"]: x.top["job"]}
        base_price = ps[0]
        base = {"price": base_price, "job": jobs[base_price],
                "why": ("30-day placement: the cheapest rung" if len(ps) > 1 else
                        "30-day placement: one app at the biggest allowed job (no rung cut more overpay)")}
        plan[cap] = {"base": base, "variants": [{"price": p, "job": jobs[p]} for p in ps[1:]]}
    out = {}
    for cap in sorted(plan):
        rec, row = recs[cap], plan[cap]
        taken = {n.split("--", 1)[1] for n in pinned if n.startswith(f"storyboard/fal-{cap}--")}
        # main's names, then the phase-1 names, then this file's own earlier names (so a rerun keeps them)
        old = [*((existing.get(cap) or {}).get("apps") or []), *_phase1_apps(rec, phase1.get(cap, [])),
               *((previous.get(cap) or {}).get("variants") or [])]
        labels, variants = set(), []
        for v in row["variants"]:
            job = v["job"]
            keep = next((a for a in old if _same_job(rec, a, job)), None)
            if keep:
                label = keep["label"]
                extra = {"phase1_max": keep["phase1_max"]} if "phase1_max" in keep else {}
            else:
                extra = {}
                # A label named by the job (tier, size, unit) means that job wherever it was given before, so it
                # may be given again. A price label (c<cents>) never takes a name already given for this model.
                label = br._job_label(rec, float(job["quantity"]), job["args"])
                if not label:
                    label = base_label = f"c{math.ceil(v['price'] * 100 - 1e-9)}"
                    k = 2
                    while label in taken or label in labels:
                        label, k = f"{base_label}r{k}", k + 1
            labels.add(label)
            variants.append({"label": label, "quantity": float(job["quantity"]), "args": job["args"],
                             "price": v["price"], **extra})
        base = dict(row["base"])
        if "job" in base:
            base["job"] = {"quantity": float(base["job"]["quantity"]), "args": base["job"]["args"]}
        out[cap] = {"base": base, "variants": variants}
    stats = {"steps": len(steps), "apps_per_host": count}
    return out, {"models": m, "steps": steps, **stats}


def _best(busy: dict):
    best = (0.0, None, None)
    for cap in sorted(busy):
        gain, price = busy[cap].best_step()
        if price is not None and gain > best[0] + 1e-12:
            best = (gain, cap, price)
    return best


def render(doc: dict) -> str:
    lines = ["{"]
    lines.append(f' "_what": {json.dumps(doc["_what"])},')
    lines.append(f' "_placement": {json.dumps(doc["_placement"], sort_keys=True)},')
    lines.append(' "models": {')
    items = list(doc["models"].items())
    for i, (cap, row) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(f"  {json.dumps(cap)}: {json.dumps(row, sort_keys=True)}{comma}")
    lines += [" }", "}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--traffic", required=True, help="the 30-day job histogram (not committed)")
    parser.add_argument("--existing", required=True, help="rates.json of the release hosts run today")
    parser.add_argument("--check", action="store_true", help="fail instead of writing when rungs-v5.json differs")
    args = parser.parse_args(argv)
    load = lambda p: json.loads(pathlib.Path(p).read_text())  # noqa: E731
    models = load(br.MODELS)
    recs, _, _ = br.records(models, load(br.CATALOGUE), load(br.AGENT), br.load_schema(), load(br.PHASE1))
    traffic = load(args.traffic)
    placed, stats = place(models, recs, traffic, load(args.existing)["models"], load(PINNED)["fal"],
                          load(br.PHASE1)["models"],
                          load(br.RUNGS)["models"] if br.RUNGS.exists() else {})
    jobs = sum(r["n"] for r in traffic)
    fal = sum(r["n"] * (r["cost"] or 0) for r in traffic)
    over = sum(x.overpay() for x in stats["models"].values())
    doc = {
        "_what": "Each offered fal model's apps (LPA-819 plan v5), placed by prices/place_rungs.py from 30 days of "
        "real fal jobs (the histogram is not committed). base: the base app's price (and the job it is priced "
        "at); variants: each variant's label, job and price. build_rates.py checks every price against the cost "
        "function. Rerun place_rungs.py to change it; never edit a number here by hand.",
        "_placement": {"jobs_30d": jobs, "fal_usd_30d": round(fal, 2), "overpay_usd_30d": round(over, 2),
                       "apps_per_host": stats["apps_per_host"], "rungs_added": stats["steps"]},
        "models": placed,
    }
    want = render(doc)
    current = br.RUNGS.read_text() if br.RUNGS.exists() else ""
    print(f"placed {stats['steps']} rungs; {stats['apps_per_host']} apps per host; 30-day overpay ${over:.2f}",
          file=sys.stderr)
    if current == want:
        return 0
    if args.check:
        print("rungs-v5.json differs from a fresh placement", file=sys.stderr)
        return 1
    br.RUNGS.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
