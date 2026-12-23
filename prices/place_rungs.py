#!/usr/bin/env python3
"""Place each fal model's apps from 30 days of real jobs (LPA-819 plan v5, design item 7); write inputs/rungs-v5.json.

    python prices/place_rungs.py --traffic <30-day histogram.json> --existing <release-rates.json> [--check]

The histogram is NOT committed: it is a list of {cap, args (size arguments only), cost (fal's cost), n}. Only the
result is: inputs/rungs-v5.json, which build_rates.py reads and checks against the cost function. `--existing` is
the rate table of the release hosts run today. Export it with build_rates.py --output in the release checkout,
or use git show <release>:prices/rates.json for a release that tracked the file.

Placement (plan v5, then the host-pay rule, owner 2026-12-16):
  - each model's base app keeps its price in this file (base prices do not move); a new model starts at main's
    price, or its default request's cost where main's price does not cover it;
  - every offered, priced model gets a top app at its biggest allowed job (at most MAX_APP_USD), so no allowed job
    is left without an app;
  - the host-pay rule (build_rates.RULE_RATIO, RULE_SLACK_USD): for every job size (tier value x allowed quantity,
    fal's defaults otherwise), the cheapest app whose price covers the job is paid at most max(1.25 x its cost, its
    cost + $0.02). Every model it covers gets the fewest rungs that meet it and, among those, the ones that leave the
    least 30-day overpay (an exact dynamic program). A placement that cannot fit them under placement_budget() fails.
    A rung may sit below the base app (routing takes the cheapest covering app of the sorted ladder);
  - slots still free go, one at a time, to the rung that cuts the 30-day overpay most. Overpay = sum of n x (price
    of the cheapest app whose price covers the job - its cost); any app whose price covers a job may run it
    (sdk-service routes by cost, fal-app's guard checks cost against price), and a job above its tier's max is
    refused, not paid.
Names: keep an existing label for the same job. Prefer a job label (`1080p5s`, `5000c`) for a new rung.
Record removed variants in rungs-v5.json so future placements cannot reuse their labels.
Keep the release, phase-1 and previous placement labels reserved during placement.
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


def _base(cap: str, x: Model, recs: dict, previous: dict) -> dict:
    """The model's base app: its price in the rungs file today (base prices do not move, owner 2026-12-16), else
    main's price where it covers the default request, else the default request's cost."""
    if cap in previous:
        base = dict(previous[cap]["base"])
        if "job" in base:
            base["job"] = {"quantity": float(base["job"]["quantity"]), "args": base["job"]["args"]}
        if "job" in base:  # fal's price for the base job changed (a model re-priced by tier): the base follows it
            c, _, reason = sv.request_cost(br._size(recs[cap]), dict(base["job"]["args"]),
                                           quantity=float(base["job"]["quantity"]))
            if reason is not None and x.default:  # the base job is no longer allowed: the default request
                return {"price": br._price(x.default["cost"]),
                        "job": {k: x.default[k] for k in ("quantity", "args")},
                        "why": f"the default request (the base job is no longer allowed: {reason})"}
            cost = br._price(c) if reason is None else None
            if cost is not None and abs(cost - float(base["price"])) > sv.EPSILON:
                base["price"] = cost
                base["why"] = f"its job's cost under fal's current price (was ${float(previous[cap]['base']['price']):g})"
        if float(base["price"]) > br.MAX_APP_USD + sv.EPSILON:  # one payment cannot carry it: the new biggest job
            return {"price": x.top["price"], "job": x.top["job"],
                    "why": f"the biggest allowed job (the base, ${float(base['price']):g}, is above one payment, "
                           f"${br.MAX_APP_USD:g})"}
        return base
    main = float(recs[cap]["base"]["price"])
    if x.default and not sv.covers(main, x.default["cost"]):
        return {"price": br._price(x.default["cost"]), "job": {k: x.default[k] for k in ("quantity", "args")},
                "why": "the default request (main's price does not cover it)"}
    return {"price": main, "why": "main's price"}


def _rule_rungs(rec: dict, fixed: list[float], x: "Model | None" = None) -> dict[float, dict]:
    """The fewest rungs (price: job) that, with the `fixed` prices, meet the host-pay rule on every job size; among
    those, the ones that leave the least 30-day overpay on the model's histogram (`x`). Exact: a dynamic program over
    the candidate prices (every rule job's price, and the histogram's), cheapest first."""
    jobs = br.rule_jobs(rec)
    at: dict[float, dict] = {}
    for c, q, args in jobs:
        at.setdefault(br._price(c), {"quantity": q, "args": args})
    for price, job in ((x.candidates if x else {}) or {}).items():
        at.setdefault(price, job)
    fixed = sorted(set(fixed))
    top = fixed[-1]
    prices = sorted({p for p in at if p < top - sv.EPSILON} | set(fixed))
    is_fixed = [any(abs(p - f) <= sv.EPSILON for f in fixed) for p in prices]
    costs = [c for c, _, _ in jobs]
    hist = sorted(x.jobs) if x else []
    hc = [c - sv.EPSILON for c, _ in hist]
    sn, snc = [0.0], [0.0]
    for c, n in hist:
        sn.append(sn[-1] + n)
        snc.append(snc[-1] + n * c)

    def over(lo: float, hi: float) -> float:  # histogram jobs that the app at `hi` serves (cost in (lo, hi])
        i, j = bisect.bisect_right(hc, lo), bisect.bisect_right(hc, hi)
        return hi * (sn[j] - sn[i]) - (snc[j] - snc[i])

    def ok(lo: float | None, hi: float) -> bool:  # every rule job in (lo, hi] is served within its bound by `hi`
        i = 0 if lo is None else bisect.bisect_right(costs, lo + sv.EPSILON)
        return i >= len(costs) or costs[i] > hi + sv.EPSILON or hi <= br.rule_bound(costs[i]) + 1e-9

    n = len(prices)
    inf = (math.inf, math.inf)
    best = [inf] * n  # (rungs added, overpay) of the best ladder that ends at prices[i]
    back = [None] * n
    first_fixed = is_fixed.index(True)
    for i in range(n):
        if i <= first_fixed and ok(None, prices[i]):  # the cheapest app never sits above a fixed one
            best[i] = (0 if is_fixed[i] else 1, over(-math.inf, prices[i]))
        for j in range(i - 1, -1, -1):
            if not ok(prices[j], prices[i]):
                break  # a lower `lo` only adds cheaper jobs, which `hi` overpays more: no app further down fits either
            if best[j] != inf:
                cand = (best[j][0] + (0 if is_fixed[i] else 1), best[j][1] + over(prices[j], prices[i]))
                if cand < best[i]:
                    best[i], back[i] = cand, j
            if is_fixed[j]:
                break  # a ladder never skips a fixed app
    i, added = n - 1, {}
    if best[i] == inf:
        raise SystemExit(f"no ladder meets the host-pay rule for {rec.get('model_id', rec)}")
    while i is not None:
        if not is_fixed[i]:
            added[prices[i]] = at[prices[i]]
        i = back[i]
    return added


def retired_variants(previous: dict, placed: dict, retired: set[str]) -> set[str]:
    def names(placement):
        return {sv.variant_name(cap, v["label"]) for cap, row in placement.items() for v in row["variants"]}

    return retired | (names(previous) - names(placed))


def _price_label(cap: str, price: float, taken: set[str]) -> str:
    base = f"c{math.ceil(price * 100 - 1e-9)}"
    label = base
    k = 2
    while label in taken or sv.variant_name(cap, label) in br.RETIRED:
        label = f"{base}r{k}"
        k += 1
    return label


def _phase1_names_safe(cap: str, rec: dict, entry: dict, base_price: float, variants: list, rule: dict | None,
                       taken: set, earlier: list) -> None:
    """A kept phase-1 name must accept every job whose cheapest covering app it is: an sdk-service still on main skips
    a phase-1 name for a job main's phase-1 check refuses, and the job then overpays on the next rung. A kept name
    that would refuse one is renamed by its price (and loses its phase-1 max) instead; checked as
    test_size_pricing.test_no_job_skips_its_cheapest_covering_app_because_it_is_a_phase1_name checks it."""
    if not rule or not any("phase1_max" in v for v in variants):
        return
    import phase1_payloads  # noqa: PLC0415 (a test helper, loaded only here)

    size = {**br._size(rec), "phase1_rule": rule}
    tiers = list(((rec["cost"].get("tier") or {}).get("rates")) or {})
    allowed = rec.get("quantities")
    labels = {v["label"] for v in variants}
    while True:
        size["variants"] = [{"label": v["label"], "price": v["price"],
                             **({"phase1_max": v["phase1_max"]} if "phase1_max" in v else {})} for v in variants]
        e = {**entry, "price": base_price, "size": size}
        bad = None
        for payload in phase1_payloads.payloads(size, tiers):
            raw = sv.fal_arguments(e, payload)
            cost, quantity, reason = sv.request_cost(size, sv.inject_defaults(size, raw), limits=False)
            if reason is not None or (allowed and quantity not in allowed):
                continue
            covering = sv.covering(cap, e, cost)
            if not covering or covering[0][0] == cap:
                continue
            first = next(v for v in sv.variants_of(cap, e) if v["name"] == covering[0][0])
            if not sv.phase1_accepts(size, first, raw):
                bad = first["label"]
                break
        if bad is None:
            return
        v = next(v for v in variants if v["label"] == bad)
        v.pop("phase1_max")
        # the price name this file gave the same job before (so a rerun keeps it), else a new one
        same = next((a["label"] for a in earlier if "phase1_max" not in a and a["label"].startswith("c")
                     and _same_job(rec, a, v) and a["label"] not in labels), None)
        label = same or _price_label(cap, v["price"], taken | labels)
        labels.discard(bad)
        labels.add(label)
        v["label"] = label


def placement_budget() -> int:
    """The apps this placement may make. A host registers MAX_APPS_PER_HOST in all, and the build adds the shared
    apps (build_rates.shared_apps) to every host and drops each rung named in build_rates.RETIRED (each must be placed).
    So: MAX_APPS_PER_HOST - shared apps + RETIRED rungs. Without this a fresh placement goes over by the difference
    and build_rates stops ("971 apps per host")."""
    return br.MAX_APPS_PER_HOST - len(br.shared_apps()) + len(br.RETIRED)


def place(models: dict, recs: dict, traffic: list, existing: dict, phase1: dict, previous: dict,
          retired: set[str] | frozenset[str] = frozenset()) -> tuple[dict, dict]:
    offered = br.offered_caps(models, recs)
    rows = collections.defaultdict(list)
    for r in traffic:
        if r.get("cost"):
            rows[r["cap"]].append(r)
    m = {cap: Model(cap, recs[cap], models["models"][cap], rows.get(cap, [])) for cap in offered}
    count = sum(1 for e in models["models"].values() if e.get("capacity") != 0)  # one base app per active model
    bases = {cap: _base(cap, x, recs, previous) for cap, x in m.items()}
    apps: dict[str, dict[float, dict]] = {}
    for cap, x in m.items():  # every model's top app: no allowed job is left without an app
        x.prices = [bases[cap]["price"]]
        apps[cap] = {}
        if x.top["price"] > bases[cap]["price"] + sv.EPSILON:
            apps[cap][x.top["price"]] = x.top["job"]
            x.prices.append(x.top["price"])
            count += 1
    # The host-pay rule, for every model (owner, 2026-12-16): its fewest rungs that meet it (among those, the least
    # 30-day overpay). A placement that cannot fit them all under MAX_APPS_PER_HOST is an error, not a left-over.
    # Base prices do not move (owner): a stack that does not size a model sends every job to its base app, so the base
    # stays at or above the catalogue's smallest call (test_catalogue_prices). A rung may therefore sit below the base
    # app; sdk-service routes a job to the cheapest covering app (simple-infra#1669; check_quotes.routed_app).
    met = sorted(cap for cap in m if br.rule_applies(cap, recs[cap]))
    for cap in met:
        rungs = _rule_rungs(recs[cap], m[cap].prices, m[cap])
        apps[cap].update(rungs)
        m[cap].prices += list(rungs)
        count += len(rungs)
    budget = placement_budget()
    if count > budget:
        raise SystemExit(f"the host-pay rule needs {count} placed apps, above {budget} (placement_budget)")
    # Slots still free: the rung that cuts the 30-day overpay most, over the models with traffic (plan v5's greedy).
    steps = []
    busy = {cap: x for cap, x in m.items() if x.jobs}
    for cap, x in busy.items():
        for p, job in _rule_rungs(recs[cap], [x.top["price"]]).items():
            x.candidates.setdefault(p, job)
        x.candidates = {p: j for p, j in x.candidates.items() if p not in x.prices}
    while count < budget:
        gain, cap, price = _best(busy)
        if price is None:
            break
        busy[cap].prices.append(price)
        apps[cap][price] = busy[cap].candidates[price]
        steps.append((cap, price, gain))
        count += 1
    retired_by_model = collections.defaultdict(set)
    for name in retired:
        cap, _, label = name.rpartition("--")
        retired_by_model[cap].add(label)
    out = {}
    for cap in sorted(m):
        rec = recs[cap]
        # main's names, then the phase-1 names, then this file's own earlier names (so a rerun keeps them)
        old = [*((existing.get(cap) or {}).get("apps") or []), *_phase1_apps(rec, phase1.get(cap, [])),
               *((previous.get(cap) or {}).get("variants") or [])]
        blocked = retired_by_model[cap]
        old = [a for a in old if a["label"] not in blocked]
        taken = blocked | {a["label"] for a in old}
        labels, variants = set(), []
        for price in sorted(apps[cap]):
            job = apps[cap][price]
            keep = next((a for a in old if _same_job(rec, a, job)), None)
            if keep:
                label = keep["label"]
                extra = {"phase1_max": keep["phase1_max"]} if "phase1_max" in keep else {}
            else:
                extra = {}
                label = br._job_label(rec, float(job["quantity"]), job["args"])
                if not label or label in labels or label in blocked:
                    label = _price_label(cap, price, taken | labels)
            labels.add(label)
            variants.append({"label": label, "quantity": float(job["quantity"]), "args": job["args"],
                             "price": price, **extra})
        _phase1_names_safe(cap, rec, models["models"][cap], bases[cap]["price"], variants,
                           (phase1.get("_rules") or {}).get(cap), taken,
                           [v for v in (previous.get(cap) or {}).get("variants", []) if v["label"] not in blocked])
        out[cap] = {"base": bases[cap], "variants": variants}
    stats = {"steps": len(steps), "apps_per_host": count, "rule_met": met}
    return out, {"models": m, "rungs": steps, **stats}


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
    if doc.get("_retired_variants"):
        lines.append(f' "_retired_variants": {json.dumps(doc["_retired_variants"])},')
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
    sv.CLOCK = sv.LIST_CLOCK  # rungs are placed at the list rates (fal's dated offers end; LPA-819 fal-billing eval)
    load = lambda p: json.loads(pathlib.Path(p).read_text())  # noqa: E731
    models, catalogue, agent, schema, phase1 = br.load_inputs()
    recs, _, _ = br.records(models, catalogue, agent, schema, phase1)
    traffic = load(args.traffic)
    previous = load(br.RUNGS) if br.RUNGS.exists() else {}
    previous_models = previous.get("models", {})
    retired = set(previous.get("_retired_variants", ()))
    placed, stats = place(models, recs, traffic, load(args.existing)["models"],
                          {**phase1["models"], "_rules": phase1["rules"]}, previous_models, retired)
    jobs = sum(r["n"] for r in traffic)
    fal = sum(r["n"] * (r["cost"] or 0) for r in traffic)
    over = sum(x.overpay() for x in stats["models"].values())
    doc = {
        "_what": "Each offered fal model's apps (LPA-819 plan v5), placed by prices/place_rungs.py from 30 days of "
        "real fal jobs (the histogram is not committed). base: the base app's price (and the job it is priced "
        "at); variants: each variant's label, job and price. build_rates.py checks every price against the cost "
        "function. Rerun place_rungs.py to change it; never edit a number here by hand.",
        "_placement": {"jobs_30d": jobs, "fal_usd_30d": round(fal, 2), "overpay_usd_30d": round(over, 2),
                       "apps_per_host": stats["apps_per_host"], "rungs_added": stats["steps"],
                       "rule": {"ratio": br.RULE_RATIO, "slack_usd": br.RULE_SLACK_USD,
                                "met": len(stats["rule_met"])}},
        "_retired_variants": sorted(retired_variants(previous_models, placed, retired)),
        "models": placed,
    }
    want = render(doc)
    current = br.RUNGS.read_text() if br.RUNGS.exists() else ""
    print(f"{len(stats['rule_met'])} models meet the host-pay rule; "
          f"{stats['steps']} overpay rungs; {stats['apps_per_host']} apps per host; 30-day overpay ${over:.2f}",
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
