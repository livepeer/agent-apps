#!/usr/bin/env python3
"""Rollout scorecard: does a live stack serve exactly this release, and did a catalog change land cleanly?

    python3 prices/rollout_scorecard.py --sdk https://sdk.staging.livepeer.live --before <previous release commit>
        [--audit-db ~/.local/share/alt-prod-audit/alt.db] [--json out.json] [--probes probes.json]

Read-only and free: GETs and a POST /quote, no job runs. Sections, each PASS, WARN or FAIL:

  listing   GET /capabilities equals prices/schemas.json (check_caps.compare): the new caps active, the retired caps
            retired with this release's replacement, schemas and offered tiers as released.
  routing   GET /lr/offerings routes every active fal model to its app (missing: sdk-service's offerings were not
            refreshed after the app-list change, fleet-v2-infra refresh-config on the sdk VM).
  quotes    POST /quote for the whole scorecard sample, plus every cap the change retires, equals this release
            (check_quotes.compare: cost, tier, app, host pay, plan estimates, refusals). charge_usd in /quote is the
            app's price, what the host is paid: never below the cost; above the host-pay rule only warns (a job sent
            to the top app). The user pays cost x AGENT_PRICE_MARKUP; the per-model table shows that figure.
  hosts     GET /fleet/catalog: every fleet orchestrator registers exactly this release's fal apps at their prices
            (the app's price is what the host is paid), so no retired app is left on a host. External (LCC) hosts run
            their operator's image: a retired app they still advertise is not routed and only warns.
  inputs    each fal model the change adds or re-prices: its recorded inputs against fal's live OpenAPI (the same
            add_cap.prune). A required field not recorded, a field fal dropped, array items of another shape (objects
            recorded as URLs: the planner builds a request fal refuses), or an enum value fal dropped fails.
  audit     (with --audit-db) the prod-audit catalog: a retired cap still eligible for probing warns; it is retired
            there once no host advertises it.
  jobs      (with --jobs-hours N) the real jobs of the last N hours, from Loki (token: ~/.config/grafana-mcp/token):
            sdk-service `lr_rank` (the model, the app it chose, the host and its price), `lr_failure` and
            `LR dispatch failed`, and fal-app `fal_job_cost` / `fal_cost_alert` (fal's cost beside the app's
            price; written for guarded models only). A retired model dispatched, an app this release lacks, or a
            fal cost above the app's price fails; a changed model's failed dispatch, a cost alert (cost above 0.8 of
            the price) or a changed model with no job warns. Start the window after the deploy: older jobs ran on
            the previous release. For each new model it also reads sdk-service's `detached inference ... started
            cap=` / `done in Ns` / `failed in Ns` lines: jobs, successes, failures and p50/p95 seconds.

Two summary tables close the card:
  New models      per model this change adds: listed active, routed, every sample quote equal to the release, the
                  host paid at least the cost and within the host-pay rule (1.25x + $0.02) for read jobs, the user's
                  charge (cost x AGENT_PRICE_MARKUP), every fleet host registering all of its apps at the release's
                  price, and (with --jobs-hours) its jobs, success rate and latency.
  Retired models  per model this change retires, the whole path a call could take: /capabilities says retired
                  with its replacement at capacity 0, /quote refuses it as retired, no fleet host registers any of
                  its apps, how many external hosts still advertise one (not routed), and (with --jobs-hours) that
                  nothing dispatched it. The Agent refuses a retired model at plan, start and dispatch (agent#52);
                  the runbook's estimate_cost probes check that end.

--before names the release the stack ran before (a git ref of this repo; the old lock's commit): the change is the
caps added, retired and re-priced since. Exit 1 on any FAIL. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sqlite3
import re
import time
import urllib.parse
import subprocess
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import add_cap  # noqa: E402
import check_caps as cc  # noqa: E402
import check_quotes as cq  # noqa: E402
import size_variants as sv  # noqa: E402

MARKUP = 1.0476  # the Agent's AGENT_PRICE_MARKUP: the user pays the cost x this
FAL = "storyboard/fal-"
SHARED = "storyboard/falpay-"


def get_json(url: str, bearer: str | None = None, timeout: float = 60.0):
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as res:  # noqa: S310
        return json.loads(res.read())


def caps_at(ref: str | None) -> dict:
    if ref is None:
        return json.loads((REPO / "caps.json").read_text())["caps"]
    out = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:caps.json"], capture_output=True, text=True,
                         check=True).stdout
    return json.loads(out)["caps"]


def changes(before: dict, now: dict) -> dict:
    """{"added", "retired", "repriced"}: caps active now and not before; retired now and active before; active in
    both with a different cost or price guard."""
    def active(rows, c):
        return c in rows and rows[c].get("status", "active") == "active"
    added = sorted(c for c in now if active(now, c) and not active(before, c))
    retired = sorted(c for c in now if now[c].get("status") == "retired" and active(before, c))
    repriced = sorted(c for c in now if active(now, c) and active(before, c)
                      and ((now[c].get("cost"), (now[c].get("fal") or {}).get("guard"))
                           != (before[c].get("cost"), (before[c].get("fal") or {}).get("guard"))))
    return {"added": added, "retired": retired, "repriced": repriced}


def expected_apps(models: dict | None = None) -> dict[str, float | None]:
    """{app: price} every fleet orchestrator registers for this release: each active model's base app and size
    variants, and the shared price-step apps. None: models.json sets no price (fal-app's default applies), so only
    the app's presence is checked."""
    doc = models or json.loads(cq.MODELS.read_text())
    out = {}
    for cap, e in doc["models"].items():
        if e.get("capacity") == 0:
            continue
        out[FAL + cap] = float(e["price"]) if "price" in e else None
        for v in (e.get("size") or {}).get("variants") or []:
            out[f"{FAL}{cap}--{v['label']}"] = float(v["price"])
    shared = doc.get("shared") or {}
    for app in shared.get("apps") or []:  # named falpay-c<cents>, served as <app_prefix><name>
        out[shared.get("app_prefix", "storyboard/") + app["name"]] = float(app["price"])
    return out


def cap_of(app: str) -> str | None:
    return app[len(FAL):].split("--", 1)[0] if app.startswith(FAL) else None


class Card:
    def __init__(self):
        self.rows: list[dict] = []
        self.facts: dict[str, dict] = {}  # per-model facts the sections gather, for the two summary tables

    def fact(self, kind: str, cap: str, **values):
        self.facts.setdefault(kind, {}).setdefault(cap, {}).update(values)

    def add(self, section: str, level: str, message: str, **data):
        self.rows.append({"section": section, "level": level, "message": message, **data})

    def level(self, section: str) -> str:
        levels = {r["level"] for r in self.rows if r["section"] == section}
        return "FAIL" if "FAIL" in levels else "WARN" if "WARN" in levels else "PASS"


def check_listing(card: Card, rows: dict, change: dict):
    want = json.loads(cq.SCHEMAS.read_text())["caps"]
    for problem in cc.compare(want, rows):
        cap = problem.split(":", 1)[0]
        source = str((rows.get(cap) or {}).get("source") or "")
        if problem.endswith("not in schemas.json") and source and ".livepeer.live" not in source:
            # a tool an outside host serves (livebit.ca's hyperframes-render): not this release's to list
            card.add("listing", "INFO", f"{cap}: served by an outside host ({source}), not part of this release")
            continue
        card.add("listing", "FAIL", problem)
    for cap in change["added"] + change["retired"]:
        row = rows.get(cap) or {}
        card.fact("listing", cap, present=cap in rows, status=row.get("status", "active") if cap in rows else None,
                  replacement=row.get("replacement"), capacity=row.get("capacity"))
    listed_new = [c for c in change["added"] if (rows.get(c) or {}).get("status", "active") == "active" and c in rows]
    gone = [c for c in change["retired"] if (rows.get(c) or {}).get("status") == "retired"]
    card.add("listing", "INFO", f"{len(rows)} capabilities served; {len(listed_new)}/{len(change['added'])} new ones "
                                f"active; {len(gone)}/{len(change['retired'])} retired ones answer retired")


def check_routing(card: Card, offerings: dict):
    models = json.loads(cq.MODELS.read_text())["models"]
    got = offerings.get("offerings") or {}
    active = [c for c, e in models.items() if e.get("capacity") != 0]
    for cap in active:
        app = (got.get(cap) or {}).get("app")
        card.fact("routing", cap, app=app)
        if app != FAL + cap:
            card.add("routing", "FAIL", f"{cap}: /lr/offerings routes it to {app!r}, not {FAL + cap!r}"
                                        " (refresh sdk-service's offerings: fleet-v2-infra refresh-config, vm sdk)")
    card.add("routing", "INFO", f"{len(active)} active fal models; {sum(1 for c in active if c in got)} routed")


def check_quotes(card: Card, sdk: str, change: dict, bearer: str | None, markup: float) -> dict:
    sample = json.loads(cq.SAMPLE.read_text())
    items = list(sample["items"]) + [{"capability": c, "params": {}, "expect": "refused",
                                      "note": "retired by this change"}
                                     for c in change["retired"]]
    tables = cq.load_tables()
    remote = cq.post_quotes(sdk, items, bearer)
    per_cap: dict[str, dict] = {}
    for index, item in enumerate(items):
        cap = item["capability"]
        local = cq.local_quote(item, tables)
        answer = remote[index] if index < len(remote) else None
        if not isinstance(answer, dict):
            failures, warnings = [f"{cap}: the SDK gave no answer ({answer!r})"], []
        else:
            failures, warnings = cq.compare(item, local, answer, strict_listed=False, fal=tables.get("fal", ()))
        if isinstance(answer, dict) and answer.get("offered") and isinstance(answer.get("charge_usd"), (int, float)):
            cost, pay = answer.get("cost_usd"), answer["charge_usd"]
            if isinstance(cost, (int, float)) and cost > 0:
                if pay < cost - cq.TOLERANCE_USD:
                    failures.append(f"{cap}: the host is paid ${pay:.6f} for a job that costs ${cost:.6f}")
                elif local.get("how") in ("read", "measured") and pay > sv.rule_bound(cost) + cq.TOLERANCE_USD:
                    warnings.append(f"{cap}: the host is paid ${pay:.6f} for a ${cost:.6f} job, above the rule")
        if cap in change["retired"]:
            card.fact("quote", cap, offered=bool(isinstance(answer, dict) and answer.get("offered")),
                      reason=(answer or {}).get("reason") if isinstance(answer, dict) else None,
                      replacement=(answer or {}).get("replacement") if isinstance(answer, dict) else None)
        stats = per_cap.setdefault(cap, {"items": 0, "failed": 0, "costs": [], "ratios": []})
        stats["items"] += 1
        stats["failed"] += bool(failures)
        if local.get("offered") and local.get("how") in ("read", "measured") and local["cost_usd"] > 0:
            stats["costs"].append(local["cost_usd"])
            stats["ratios"].append(local["charge_usd"] / local["cost_usd"])
        for m in failures:
            card.add("quotes", "FAIL", m, item=item)
        for m in warnings:
            card.add("quotes", "WARN", m, item=item)
    failed = sum(s["failed"] for s in per_cap.values())
    card.add("quotes", "INFO", f"{len(items)} items quoted ({len(change['retired'])} retired names); "
                               f"{failed} items failed")
    table = {}
    for cap in change["added"] + change["repriced"]:
        s = per_cap.get(cap)
        if not s:
            card.add("quotes", "FAIL", f"{cap}: changed by this release but the sample has no item for it")
            continue
        table[cap] = {"items": s["items"], "failed": s["failed"],
                      "cost_min": min(s["costs"], default=None), "cost_max": max(s["costs"], default=None),
                      "user_charge_min": round(min(s["costs"]) * markup, 4) if s["costs"] else None,
                      "user_charge_max": round(max(s["costs"]) * markup, 4) if s["costs"] else None,
                      "host_pay_over_cost_max": round(max(s["ratios"]), 3) if s["ratios"] else None,
                      "host_pay_within_rule": all(r <= sv.rule_bound(c) / c + 1e-9
                                                  for c, r in zip(s["costs"], s["ratios"]))}
    return table


def check_inputs(card: Card, change: dict, fetch=add_cap.fetch_openapi):
    """Each fal model this change adds or re-prices, its recorded inputs (inputs/fal-input-schemas.json) against fal's
    live OpenAPI, cut by the same add_cap.prune. What a planner would build wrong fails: a required field we do not
    record, a field fal no longer has, an array whose items differ (pixverse-v7-ref2v: objects recorded as plain
    URLs, a 422 at fal), an enum value fal no longer takes. Other drift (a new optional field, a default) warns."""
    recorded = json.loads(add_cap.FAL_INPUT.read_text())["caps"]
    caps = [c for c in change["added"] + change["repriced"] if c in recorded]
    for cap in caps:
        mine = recorded[cap]
        try:
            live = add_cap.prune(fetch(mine["endpoint"]), mine["endpoint"])
        except (OSError, ValueError, SystemExit) as exc:
            card.add("inputs", "WARN", f"{cap}: fal's schema for {mine['endpoint']} could not be read ({exc})")
            continue
        fails, warns = [], []
        if set(live["required"]) - set(mine["required"]):
            fails.append(f"fal requires {sorted(set(live['required']) - set(mine['required']))}, not recorded")
        for name, field in mine["fields"].items():
            got = live["fields"].get(name)
            if got is None:
                fails.append(f"{name}: recorded, but fal has no such field")
                continue
            if field.get("items") != got.get("items"):
                fails.append(f"{name}: items recorded as {json.dumps(field.get('items'))[:120]}, fal takes "
                             f"{json.dumps(got.get('items'))[:120]}")
            gone = [v for v in field.get("enum") or [] if v not in (got.get("enum") or [])]
            if gone and got.get("enum"):
                fails.append(f"{name}: fal no longer takes {gone}")
            for key in ("default", "maxLength", "minItems", "maxItems"):
                if field.get(key) != got.get(key):
                    warns.append(f"{name}.{key}: recorded {field.get(key)!r}, fal {got.get(key)!r}")
        for name in sorted(set(live["fields"]) - set(mine["fields"])):
            warns.append(f"{name}: a new fal field, not recorded")
        for m in fails:
            card.add("inputs", "FAIL", f"{cap}: {m} (refresh: add_cap.py {cap} {mine['endpoint']} --refresh-schema)")
        for m in warns:
            card.add("inputs", "WARN", f"{cap}: {m}")
    card.add("inputs", "INFO", f"{len(caps)} changed fal models checked against fal's live input schema")


def check_hosts(card: Card, fleet: dict, change: dict, retired_all: set[str]):
    want = expected_apps()
    fleet_hosts = 0
    stale: dict[str, set[str]] = {}
    for orch in fleet.get("orchestrators") or []:
        apps = {r["app"]: r.get("price_usd") for r in orch.get("runners") or []
                if isinstance(r.get("app"), str) and r["app"].startswith(("storyboard/fal", SHARED))}
        if not apps:
            continue
        host = orch.get("host")
        for app in apps:
            cap = cap_of(app)
            if cap in change["retired"] or cap in change["added"]:
                key = "fleet_hosts" if orch.get("source") == "fleet" else "external_hosts"
                card.facts.setdefault("hosts", {}).setdefault(cap, {}).setdefault(key, set()).add(host)
        if orch.get("source") == "fleet":
            fleet_hosts += 1
            for cap in change["added"]:
                mine = {a for a in want if cap_of(a) == cap}
                ok = mine <= set(apps) and all(want[a] is None or (isinstance(apps[a], (int, float)) and abs(
                    apps[a] - want[a]) <= cq.TOLERANCE_USD) for a in mine)
                card.facts.setdefault("hosts", {}).setdefault(cap, {}).setdefault("complete", []).append(ok)
            missing = sorted(set(want) - set(apps))
            extra = sorted(set(apps) - set(want))
            if missing:
                card.add("hosts", "FAIL", f"{host}: {len(missing)} apps of this release not registered, e.g. "
                                          f"{missing[:5]}", host=host, apps=missing)
            retired_extra = [a for a in extra if cap_of(a) in retired_all]
            if retired_extra:
                card.add("hosts", "FAIL", f"{host}: still registers {len(retired_extra)} apps of retired caps, e.g. "
                                          f"{retired_extra[:5]}", host=host, apps=retired_extra)
            other = sorted(set(extra) - set(retired_extra))
            if other:
                card.add("hosts", "FAIL", f"{host}: registers {len(other)} apps this release drops, e.g. "
                                          f"{other[:5]}", host=host, apps=other)
            wrong = sorted(a for a in set(apps) & set(want) if want[a] is not None and (
                not isinstance(apps[a], (int, float)) or abs(apps[a] - want[a]) > cq.TOLERANCE_USD))
            if wrong:
                card.add("hosts", "FAIL", f"{host}: {len(wrong)} apps paid other than this release, e.g. "
                         + ", ".join(f"{a} ${apps[a]} (release ${want[a]})" for a in wrong[:5]), host=host, apps=wrong)
            if not (missing or extra or wrong):
                card.add("hosts", "INFO", f"{host}: {len(apps)} fal apps, all at this release's price")
        else:
            for app in apps:
                if cap_of(app) in retired_all:
                    stale.setdefault(app, set()).add(host)
    if fleet_hosts == 0:
        card.add("hosts", "FAIL", "no fleet orchestrator registers a fal app")
    changed = set(change["retired"])
    mine = {a: h for a, h in stale.items() if cap_of(a) in changed}
    if mine:
        hosts = set().union(*mine.values())
        card.add("hosts", "WARN", f"{len(hosts)} external hosts still advertise {len(mine)} apps this change retires "
                                  f"(not routed: their operators' images list them): {sorted(mine)[:8]}",
                 apps=sorted(mine), hosts=sorted(hosts))
    card.facts.setdefault("meta", {})["fleet_hosts"] = fleet_hosts
    card.add("hosts", "INFO", f"{fleet_hosts} fleet orchestrators checked against {len(want)} apps")


def check_audit(card: Card, db: pathlib.Path, change: dict):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT cap, COUNT(*), SUM(eligible) FROM dim_cap WHERE retired_at IS NULL "
                           f"AND cap IN ({','.join('?' * len(change['retired']))}) GROUP BY cap",
                           change["retired"]).fetchall() if change["retired"] else []
    finally:
        con.close()
    for cap, n, eligible in rows:
        if eligible:
            card.add("audit", "WARN", f"{cap}: the audit still probes it on {eligible} of {n} hosts (it stops once "
                                      "they no longer advertise it)")
    card.add("audit", "INFO", f"{len(change['retired'])} retired caps; {len(rows)} still in the audit catalog")


LOKI = "https://ardentshore1170.grafana.net/api/datasources/proxy/uid/grafanacloud-logs/loki/api/v1/query_range"
LOKI_TOKEN = pathlib.Path("~/.config/grafana-mcp/token").expanduser()


def loki(query: str, hours: float, token: str, limit: int = 5000) -> list[str]:
    """The lines matching `query` in the last `hours`, oldest first (paged past Loki's per-query limit)."""
    end = int(time.time() * 1e9)
    cur = end - int(hours * 3600 * 1e9)
    out: list[str] = []
    while cur < end:
        qs = urllib.parse.urlencode({"query": query, "start": cur, "end": end, "limit": limit,
                                     "direction": "forward"})
        req = urllib.request.Request(f"{LOKI}?{qs}", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=60) as res:  # noqa: S310 - the fleet's own Grafana
            vals = sorted((int(ts), line) for st in json.load(res)["data"]["result"] for ts, line in st["values"])
        if not vals:
            break
        out += [line for _, line in vals]
        if len(vals) < limit:
            break
        cur = vals[-1][0] + 1
    return out


def _payload(line: str) -> dict | None:
    start = line.find("{")
    try:
        return json.loads(line[start:]) if start >= 0 else None
    except ValueError:
        return None


def check_jobs(card: Card, env: str, hours: float, change: dict, retired_all: set[str], token: str):
    want = expected_apps()
    models = json.loads(cq.MODELS.read_text())["models"]
    by_model_id: dict[str, list[str]] = {}
    for cap, e in models.items():
        by_model_id.setdefault(e.get("model_id"), []).append(cap)
    watched = set(change["added"]) | set(change["repriced"])
    sdk = f'{{service_name="sdk-service", environment="{env}"}}'
    fal = f'{{service_name="fal-app", environment="{env}"}}'
    ran: dict[str, int] = {}
    used: dict[str, dict[str, float | None]] = {}
    for line in loki(sdk + ' |= "lr_rank"', hours, token):
        row = _payload(line) or {}
        cap, app = row.get("capability"), row.get("app")
        if not cap or not app:
            continue
        if cap in retired_all:
            card.add("jobs", "FAIL", f"{cap}: retired, but dispatched to {app}", line=line[:300])
            n = card.facts.setdefault("dispatched", {}).setdefault(cap, {"n": 0})
            n["n"] += 1
            continue
        if not str(app).startswith(("storyboard/fal", SHARED)):
            continue
        ran[cap] = ran.get(cap, 0) + 1
        if app not in want:
            card.add("jobs", "FAIL", f"{cap}: dispatched to {app}, an app this release does not have", line=line[:300])
            continue
        # The host is paid its app's registered price (the hosts section checks it against this release); the
        # line's price_wei is the job's own estimate, not the app's price, so it is not compared.
        if cap in watched:
            used.setdefault(cap, {}).setdefault(app, want[app])
    for line in loki(sdk + ' |~ "lr_failure|LR dispatch failed"', hours, token):
        row = _payload(line) or {}
        cap = row.get("capability")
        if cap is None:
            m = re.search(r"LR dispatch failed for (\S+)", line)
            cap = m.group(1) if m else None
        if cap in watched:
            card.add("jobs", "WARN", f"{cap}: a dispatch failed or was refused: {line[24:260]}")
    for line in loki(fal + ' |~ "fal_job_cost|fal_cost_alert"', hours, token):
        row = _payload(line) or {}
        caps = by_model_id.get(row.get("model_id"), [])
        cost, price = row.get("cost"), row.get("price")
        if not isinstance(cost, (int, float)) or not isinstance(price, (int, float)):
            continue
        name = "/".join(caps) or row.get("model_id")
        if cost > price + cq.TOLERANCE_USD:
            card.add("jobs", "FAIL", f"{name}: fal billed ${cost:.4f}, the host was paid ${price} (underpaid)")
        elif row.get("event") == "fal_cost_alert":
            card.add("jobs", "WARN", f"{name}: fal billed ${cost:.4f} of the ${price} app price "
                                     f"({cost / price:.0%}, above the 80% alert)")
    # performance of the new models: sdk-service's detached inference lines, joined by job id
    started: dict[str, str] = {}
    perf: dict[str, dict] = {c: {"jobs": 0, "ok": 0, "failed": 0, "secs": []} for c in change["added"]}
    for line in loki(sdk + ' |~ "detached inference inf_"', hours, token):
        m = re.search(r"detached inference (inf_\w+) started cap=(\S+)", line)
        if m:
            started[m.group(1)] = m.group(2)
            continue
        m = re.search(r"detached inference (inf_\w+) (done|failed) in ([0-9.]+)s", line)
        if m and started.get(m.group(1)) in perf:
            p = perf[started[m.group(1)]]
            p["jobs"] += 1
            if m.group(2) == "done":
                p["ok"] += 1
                p["secs"].append(float(m.group(3)))
            else:
                p["failed"] += 1
    for cap, p in perf.items():
        secs = sorted(p.pop("secs"))
        p["p50_s"] = secs[len(secs) // 2] if secs else None
        p["p95_s"] = secs[min(len(secs) - 1, int(len(secs) * 0.95))] if secs else None
        card.fact("perf", cap, **p)
        if p["jobs"] and not p["ok"]:
            card.add("jobs", "FAIL", f"{cap}: {p['jobs']} jobs, none succeeded")
        elif p["failed"]:
            card.add("jobs", "WARN", f"{cap}: {p['failed']} of {p['jobs']} jobs failed")
    for cap in sorted(watched):
        apps = ", ".join(f"{a} (${p})" for a, p in sorted((used.get(cap) or {}).items()))
        card.add("jobs", "INFO" if ran.get(cap) else "WARN",
                 f"{cap}: {ran.get(cap, 0)} jobs dispatched in the last {hours:g} h" + (f" on {apps}" if apps else ""))


def new_models(card: Card, change: dict, table: dict, markup: float) -> list[dict]:
    """One row per added model: is it listed, routed, priced by our rule for host and user, on every fleet host, and
    performing. `ok` is False on any hard miss (a perf gap with no jobs is not one: run the smokes)."""
    out = []
    f = card.facts
    fleet = (f.get("meta") or {}).get("fleet_hosts")
    for cap in change["added"]:
        lst, q, h = (f.get("listing") or {}).get(cap, {}), table.get(cap, {}), (f.get("hosts") or {}).get(cap, {})
        perf = (f.get("perf") or {}).get(cap)
        row = {"model": cap,
               "listed": lst.get("status") == "active" if lst else None,
               "routed": ((f.get("routing") or {}).get(cap) or {}).get("app") == FAL + cap if f.get("routing") else None,
               "quotes_ok": (q.get("failed") == 0) if q else None,
               "host_pay_ok": q.get("host_pay_within_rule") if q else None,
               "host_over_cost_max": q.get("host_pay_over_cost_max"),
               "user_pays": (q.get("user_charge_min"), q.get("user_charge_max")) if q else None,
               "on_hosts": (f"{sum(h.get('complete') or [])}/{fleet}" if fleet is not None else None),
               "perf": perf}
        hard = [row["listed"], row["routed"], row["quotes_ok"], row["host_pay_ok"]]
        hosts_ok = fleet is None or (fleet and sum(h.get("complete") or []) == fleet)
        perf_ok = not perf or not perf["jobs"] or perf["ok"] > 0
        row["ok"] = all(x is not False for x in hard) and hosts_ok and perf_ok
        out.append(row)
    return out


def retired_models(card: Card, change: dict) -> list[dict]:
    """One row per retired model: every way a call could still reach it."""
    out = []
    f = card.facts
    want_rep = {c: r.get("replacement") for c, r in caps_at(None).items()}
    for cap in change["retired"]:
        lst, q = (f.get("listing") or {}).get(cap), (f.get("quote") or {}).get(cap)
        h = (f.get("hosts") or {}).get(cap, {})
        row = {"model": cap, "replacement": want_rep.get(cap),
               "listed_retired": (lst.get("status") == "retired" and lst.get("replacement") == want_rep.get(cap)
                                  and not lst.get("capacity")) if lst else None,
               "quote_refused": (not q["offered"] and q["reason"] == "retired") if q else None,
               "fleet_hosts": len(h.get("fleet_hosts") or ()) if "hosts" in f else None,
               "external_hosts": len(h.get("external_hosts") or ()) if "hosts" in f else None,
               "dispatched": ((f.get("dispatched") or {}).get(cap) or {}).get("n", 0) if "perf" in f else None}
        row["clean"] = (row["listed_retired"] is not False and row["quote_refused"] is not False
                        and not row["fleet_hosts"] and not row["dispatched"])
        if not row["clean"]:
            card.add("retired", "FAIL", f"{cap}: not cleanly retired: {row}")
        out.append(row)
    if out:
        card.add("retired", "INFO", f"{sum(r['clean'] for r in out)}/{len(out)} retired models clean end to end")
    return out


def _mark(v) -> str:
    return "-" if v is None else "yes" if v is True else "NO" if v is False else str(v)


def probes(change: dict, markup: float, per: int = 3) -> list[dict]:
    """For the MCP checks: per changed cap, the cheapest, a middle and the dearest offered sample job, with the
    estimate_cost the Agent must show (cost x markup) and the app and host pay /quote must name."""
    tables = cq.load_tables()
    out = []
    items = json.loads(cq.SAMPLE.read_text())["items"]
    for cap in change["added"] + change["repriced"]:
        offered = []
        for item in items:
            if item["capability"] != cap:
                continue
            q = cq.local_quote(item, tables)
            if q.get("offered") and q.get("how") == "read":
                offered.append((q["cost_usd"], item, q))
        offered.sort(key=lambda t: t[0])
        if not offered:
            continue
        picks = [offered[0], offered[len(offered) // 2], offered[-1]][:per]
        seen = set()
        for cost, item, q in picks:
            key = json.dumps(item["params"], sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            out.append({"capability": cap, "params": item["params"], "cost_usd": round(cost, 6),
                        "estimate_usd": round(cost * markup, 4), "app": q["app"], "host_pay_usd": q["charge_usd"]})
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk", required=True, help="sdk-service base URL, e.g. https://sdk.staging.livepeer.live")
    parser.add_argument("--before", help="git ref of the release the stack ran before (the old lock's commit)")
    parser.add_argument("--audit-db", type=pathlib.Path, help="the prod-audit SQLite DB, read-only")
    parser.add_argument("--jobs-hours", type=float, help="check the real jobs of the last N hours (Loki)")
    parser.add_argument("--env", choices=["staging", "prod"], help="Loki environment (default: from --sdk)")
    parser.add_argument("--markup", type=float, default=MARKUP, help="the Agent's AGENT_PRICE_MARKUP")
    parser.add_argument("--json", type=pathlib.Path, help="write every row here")
    parser.add_argument("--probes", type=pathlib.Path, help="write the MCP estimate_cost probes here")
    parser.add_argument("--skip", action="append", default=[], choices=["listing", "routing", "quotes", "hosts", "inputs"])
    parser.add_argument("--bearer-env", help="name of an env var holding a bearer token for the SDK")
    args = parser.parse_args(argv)
    bearer = os.environ.get(args.bearer_env, "") if args.bearer_env else None
    sdk = args.sdk.rstrip("/")
    now = caps_at(None)
    change = changes(caps_at(args.before), now) if args.before else {"added": [], "retired": [], "repriced": []}
    retired_all = {c for c, r in now.items() if r.get("status") == "retired"}
    card = Card()
    table = {}
    if "listing" not in args.skip:
        check_listing(card, cc.rows_of(get_json(sdk + "/capabilities", bearer)), change)
    if "routing" not in args.skip:
        check_routing(card, get_json(sdk + "/lr/offerings", bearer))
    if "quotes" not in args.skip:
        table = check_quotes(card, sdk, change, bearer, args.markup)
    if "hosts" not in args.skip:
        check_hosts(card, get_json(sdk + "/fleet/catalog", bearer), change, retired_all)
    if "inputs" not in args.skip:
        check_inputs(card, change)
    if args.audit_db:
        check_audit(card, args.audit_db.expanduser(), change)
    if args.jobs_hours:
        env = args.env or ("staging" if "staging" in sdk else "prod")
        check_jobs(card, env, args.jobs_hours, change, retired_all, LOKI_TOKEN.read_text().strip())

    news = new_models(card, change, table, args.markup)
    olds = retired_models(card, change)
    print(f"Rollout scorecard: {sdk}  (change since {args.before or '-'}: +{len(change['added'])} added, "
          f"{len(change['retired'])} retired, {len(change['repriced'])} re-priced)")
    sections = [s for s in ("listing", "routing", "quotes", "hosts", "inputs", "audit", "jobs", "retired") if any(r["section"] == s for r in card.rows)]
    for s in sections:
        rows = [r for r in card.rows if r["section"] == s]
        print(f"\n[{card.level(s)}] {s}")
        for level in ("FAIL", "WARN", "INFO"):
            shown = [r for r in rows if r["level"] == level]
            for r in shown[:25]:
                print(f"  {level} {r['message']}")
            if len(shown) > 25:
                print(f"  {level} ... and {len(shown) - 25} more (see --json)")
    if table:
        print(f"\nChanged models (user pays cost x {args.markup}; host pay / cost is the worst sample job):")
        print(f"  {'model':26} {'items':>5} {'failed':>6} {'user pays':>19} {'host/cost':>9}")
        for cap, t in table.items():
            span = (f"${t['user_charge_min']:.4f}-${t['user_charge_max']:.4f}" if t["user_charge_min"] is not None
                    else "-")
            ratio = f"{t['host_pay_over_cost_max']:.3f}" if t["host_pay_over_cost_max"] else "-"
            print(f"  {cap:26} {t['items']:>5} {t['failed']:>6} {span:>19} {ratio:>9}")
    if news:
        print("\nNew models (host paid >= cost and within 1.25x + $0.02; the user pays cost x markup):")
        print(f"  {'model':22} {'listed':>6} {'routed':>6} {'quotes':>6} {'host':>5} {'host/cost':>9} "
              f"{'user pays':>17} {'on hosts':>8} {'jobs ok/n':>9} {'p50 s':>6} {'p95 s':>6}  ok")
        for r in news:
            span = (f"${r['user_pays'][0]:.2f}-${r['user_pays'][1]:.2f}" if r["user_pays"] and r["user_pays"][0]
                    is not None else "-")
            p = r["perf"] or {}
            jobs = f"{p.get('ok', 0)}/{p.get('jobs', 0)}" if p else "-"
            print(f"  {r['model']:22} {_mark(r['listed']):>6} {_mark(r['routed']):>6} {_mark(r['quotes_ok']):>6} "
                  f"{_mark(r['host_pay_ok']):>5} {_mark(r['host_over_cost_max']):>9} {span:>17} "
                  f"{_mark(r['on_hosts']):>8} {jobs:>9} {_mark(p.get('p50_s')):>6} {_mark(p.get('p95_s')):>6}  "
                  f"{_mark(r['ok'])}")
    if olds:
        print("\nRetired models (every way a call could still reach one):")
        print(f"  {'model':24} {'replacement':22} {'listed':>6} {'quote':>6} {'fleet':>5} {'extern':>6} "
              f"{'jobs':>4}  clean")
        for r in olds:
            print(f"  {r['model']:24} {str(r['replacement'] or '-'):22} {_mark(r['listed_retired']):>6} "
                  f"{_mark(r['quote_refused']):>6} {_mark(r['fleet_hosts']):>5} {_mark(r['external_hosts']):>6} "
                  f"{_mark(r['dispatched']):>4}  {_mark(r['clean'])}")
    if args.probes:
        args.probes.write_text(json.dumps(probes(change, args.markup), indent=1) + "\n")
    if args.json:
        args.json.write_text(json.dumps({"sdk": sdk, "before": args.before, "change": change, "models": table,
                                         "new_models": news, "retired_models": olds, "rows": card.rows}, indent=1, default=str) + "\n")
    verdict = "FAIL" if any(card.level(s) == "FAIL" for s in sections) else (
        "WARN" if any(card.level(s) == "WARN" for s in sections) else "PASS")
    print(f"\nVERDICT {verdict}")
    return 1 if verdict == "FAIL" else 0


if __name__ == "__main__":
    sys.exit(main())
