#!/usr/bin/env python3
"""Check sdk-service's POST /quote against the cost function of this release (LPA-850 staging scorecard).

    python prices/check_quotes.py --sdk https://sdk.example
    python prices/check_quotes.py --offline
    python prices/check_quotes.py --generate-sample --sample /tmp/scorecard-sample.json

For each sample item ({"capability", "params", optional "expect": "unoffered"}) the local cost is worked out the
way sdk-service's `_size_cost` does it, on prices/size_variants.json with prices/size_variants.py:
fal_arguments, then inject_defaults, then request_cost(limits=False); when the size needs an input's length,
which this script does not measure, bound_cost (how = "bound"). A capability that is not size-priced here (a
tool, or a fal model listed as an exception) costs its listed per-call price (how = "listed"). A tier the table
does not rate is not offered (reason tier_unpriced).

Online, the items are POSTed to <sdk>/quote ({"items": [{"capability", "params"}]}, at most 50 per request) and it
fails (exit 1) when:
  - a rated item's cost_usd differs from the local cost by more than 1e-6, or its tier differs;
  - a fal model's listed price differs (exception models included);
  - an item the local table rates comes back offered: false;
  - an item the local table does not offer (or the sample marks expect=unoffered) comes back offered: true;
  - the sample's expectation disagrees with the local table (the sample is stale).
A tool's listed price that differs is a warning only, unless --strict-listed: until simple-infra reads the tool
list from this release (LPA-850 PR 3), the SDK's tool prices come from its own copy. An item the SDK measured
(how: measured) while this script could only bound it is reported "measured, not comparable": its cost is not
compared, but its tier still is.
--offline prints the local costs only (no network), and still fails on a stale sample.

Each offered answer carries these, all compared (within 1e-6 for the prices):
  cost_usd   fal's cost of the job (request_cost / bound_cost), or a tool's listed (release) price.
  charge_usd the price of `app`, the first app dispatch picks with every app advertised: the cheapest app of the
             model's ladder (prices/size_variants.py ladder and covering) whose price covers cost_usd and that the
             phase-1 check accepts; the top app when the size is unknown, or above max, or when none covers; the base
             app when the model is not sized on the stack or has no ladder.
  app        that app's id (storyboard/fal-<name>, or the capability name for a tool).
  charge_expected_usd and app_max no longer exist (an SDK that still answers them fails the check).
  A request with an input the SDK cannot measure at plan time (the sample's placeholder URLs, or an input left out:
  a chained step's `$s1`) is OFFERED at its bound (how: bound, plan_estimate: true): cost_usd is bound_cost (the
  largest job allowed, the longest input read as measured), on the cheapest app covering that within the host-pay
  rule (covering_candidates). Dispatch measures it and refuses it before payment if it still cannot (D3). Any other
  size that cannot be read (a duration left to fal) is offered at the bound price on the top app; it is not
  invalid_params. charge_usd may be below cost_usd (selling unchanged): that is not asserted, and the run
  reports how many items are priced so, as information.
  A tool's charge_usd is the price of the live SDK row (the host is paid what it advertises) while its cost_usd is
  the release's listed price, so for a tool the charge may differ from this release: that is a warning
  (--strict-listed: a failure), and app must be the tool's own name.
--size-variants all|<a,b,c>|@file mirrors the stack's LR_SIZE_VARIANTS ("all" is the default): a model outside the
list is not size-routed there, so it charges the base app. The staging run passes staging's list.
An SDK that answers an offered item without charge_usd or app fails the check.

--generate-sample writes the sample from the table: every rated tier of every tiered model, one item per rung of
every laddered model (the largest request that rung covers), one item for every other sized model, every
exception model, one ffmpeg tool, and the five negatives (tiers fal offers that the table does not rate).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import size_variants as sv  # noqa: E402

TABLE = HERE / "size_variants.json"
SAMPLE_EXPORT = HERE.parent / "build" / "scorecard-sample.json"
FAL_INPUT = HERE / "inputs" / "fal-input-schemas.json"
MODELS = HERE.parent / "fal-app" / "models.json"
SCHEMAS = HERE / "schemas.json"
TOOLS = HERE.parent / "tool-app" / "capabilities.ffmpeg.json"
TOLERANCE_USD = 1e-6
UNPRICED_REASON = "unpriced"  # sdk-service /quote must answer offered: false with this reason
MAX_ITEMS = 50
CATALOG_ARGS = ("default_args", "extra_args", "source_key", "source_is_list")


def parse_size_variants(value: str | None):
    """True ("all", the default) or the set of sized model names, as sdk-service reads LR_SIZE_VARIANTS: a comma list,
    or @file holding names separated by commas or newlines."""
    value = (value or "all").strip()
    if value.startswith("@"):
        value = pathlib.Path(value[1:]).read_text().replace("\n", ",")
    if value.lower() in ("1", "true", "yes", "all"):
        return True
    return {c.strip() for c in value.split(",") if c.strip()}


def load_tables(table=TABLE, models=MODELS, tools=TOOLS, size_variants=True, schemas=SCHEMAS) -> dict:
    load = lambda p: json.loads(pathlib.Path(p).read_text())  # noqa: E731
    retired = {c: r.get("replacement") for c, r in load(schemas)["caps"].items() if r.get("status") == "retired"}
    listed = {cap: float(e.get("price") or 0.0) for cap, e in load(models)["models"].items()}
    for row in load(tools):
        if row.get("kind", "tool") == "tool":
            listed[row["name"]] = float(row.get("price_usd") or 0.0)
    doc = load(table)
    sized = doc["models"]
    if size_variants is not True and (unknown := sorted(set(size_variants) - set(sized))):
        print(f"WARN --size-variants names no sized model, ignored: {', '.join(unknown)}", file=sys.stderr)
    return {"sized": sized, "retired": retired, "listed": listed, "fal": set(load(models)["models"]), "size_variants": size_variants,
            "shared": {"shared": doc.get("shared") or {}}}


def routed_app(cap: str, entry: dict, cost: float | None, above_max: bool, unknown: bool, raw: dict,
               size_variants, shared: dict | None = None) -> tuple[str, float]:
    """(app, its price): the app dispatch picks first when every app is advertised, as sdk-service `_quote_charge`
    decides it (simple-infra#1669): the base app when the model is not sized on the stack; else the cheapest covering
    app the phase-1 check accepts, the base app included (a rung may sit below the base app; prices never tie); the
    top app for an unknown size or a job above max or above the top. With a known cost the candidates are
    size_variants.covering_candidates: the model's own apps and the shared apps (`shared`: the table with its
    "shared" block), within the host-pay rule. The ladder, candidates and phase-1 check are size_variants.py's."""
    prices = dict(sv.ladder(cap, entry))
    base = f"storyboard/fal-{cap}"
    base_only = (base, prices[cap])
    if size_variants is not True and cap not in size_variants:
        return base_only
    ladder = [(f"{sv.FAL_APP_PREFIX}{name}", price) for name, price in sv.ladder(cap, entry)]
    if unknown or cost is None or above_max:
        covering = ladder[-1:]
    else:
        # The model's own apps and the shared apps, within the host-pay rule (LPA-819 d2): what sdk-service routes to.
        covering = sv.covering_candidates(cap, entry, cost, ladder, doc=shared) or ladder[-1:]
    variants = {f"{sv.FAL_APP_PREFIX}{v['name']}": v for v in sv.variants_of(cap, entry)}
    apps = [(name, price) for name, price in covering if sv.phase1_accepts(entry["size"], variants.get(name), raw)]
    return apps[0] if apps else base_only


# What an input left out at plan time stands for while its bound is computed (sdk-service _QUOTE_UNMEASURED_INPUT).
UNMEASURED_INPUT = "unmeasured:chained-input"


def _rule_inputs(size: dict) -> list:
    """The inputs a size rule reads a length from (its `inputs` and `output_follows`), each once."""
    rule = size.get("rule") or {}
    return list(dict.fromkeys(list(rule.get("inputs") or []) + ([rule["output_follows"]] if rule.get("output_follows")
                                                                else [])))


def _plan_bound(size: dict, raw: dict, measured: dict) -> float | None:
    """The plan-time bound of a job with an input not measured: every rule input that is absent (a chained step not
    sent yet) or was not measured is read at the longest length we allow, the measured ones as measured, and never
    below the cost of the largest quantity we allow. None when no rule input is missing or the bound cannot be
    priced. Same predicate as sdk-service `_plan_bound` (simple-infra#1678)."""
    names = _rule_inputs(size)
    missing = [n for n in names if n not in (measured or {})]
    if not missing:
        return None
    absent = [n for n in missing if raw.get(n) in (None, "", [])]
    filled = {**raw, **dict.fromkeys(absent, UNMEASURED_INPUT)}
    args = sv.inject_defaults(size, filled)
    limit = sv.tier_limit(size, args)
    if limit is None:
        return None
    lengths = {**{n: v for n, v in (measured or {}).items() if n in names}, **dict.fromkeys(missing, float(limit))}
    at_inputs, _, why = sv.request_cost(size, args, lengths, limits=False)
    at_quantity, _, why_q = sv.request_cost(size, args, quantity=limit, limits=False)
    costs = [c for c, w in ((at_inputs, why), (at_quantity, why_q)) if w is None and c is not None]
    return max(costs) if costs else None


def local_quote(item: dict, tables: dict) -> dict:
    """One /quote answer for `item`, worked out here: the same fields the SDK returns."""
    cap, params = item.get("capability"), item.get("params") or {}
    entry = tables["sized"].get(cap)
    name = cap.strip() if isinstance(cap, str) else cap  # sdk-service looks a name up stripped
    if name in (tables.get("retired") or {}):  # a retired cap is not sold: sdk-service /quote names its replacement
        out = {"capability": cap, "offered": False, "reason": "retired"}
        if isinstance(tables["retired"][name], str):  # no replacement key when the row names none
            out["replacement"] = tables["retired"][name]
        return out
    if entry is not None and entry.get("offered") is False:  # the release refuses it before payment (offered:false)
        return {"capability": cap, "offered": False, "reason": "not_offered", "why": entry.get("offered_why")}
    if entry is None or entry["size"].get("exception"):
        if cap not in tables["listed"]:
            return {"capability": cap, "offered": False, "reason": "unknown_capability"}
        if not tables["listed"][cap] > 0:  # a model or tool with no listed price is refused, never quoted at $0
            return {"capability": cap, "offered": False, "reason": UNPRICED_REASON}
        price = tables["listed"][cap]
        app_name = f"storyboard/fal-{cap}" if cap in tables["fal"] else cap
        return {"capability": cap, "offered": True, "cost_usd": price, "charge_usd": price,
                "app": app_name, "quantity": None, "tier": None, "how": "listed"}
    if not isinstance(params, dict):
        return {"capability": cap, "offered": False, "reason": "invalid_params"}
    size = entry["size"]
    meta = {k: entry.get(k) for k in CATALOG_ARGS}
    raw = sv.fal_arguments(meta, params)
    args = sv.inject_defaults(size, raw)
    tier_param = ((size.get("cost") or {}).get("tier") or {}).get("param")
    tier = quote_tier(size, args)
    names = sv.needs_measuring(size, args)
    measured = item.get("measured") or None  # {param: length} as sdk-service would probe it (--media)
    cost, quantity, reason = sv.request_cost(size, args, measured, limits=False)
    if reason == sv.UNPRICED:
        return {"capability": cap, "offered": False, "reason": "tier_unpriced"}
    how = "measured" if measured else "read"
    above_max = False
    unknown = False  # the size cannot be read: dispatch sends the job to the top app
    unmeasured = reason == sv.UNKNOWN and bool(names) and len(measured or {}) < len(names)
    over = reason is None and sv.request_cost(size, args, measured)[2] == sv.ABOVE_MAX
    if reason in (None, sv.UNKNOWN) and not over:
        # Any rule input this script was not given a length for, or one not sent yet (a chained plan step's `$s1`).
        # sdk-service /quote (simple-infra#1678, _quote_absent_inputs_at_bound) offers it at its plan bound
        # (plan_estimate): missing inputs at the longest length allowed, measured ones as measured, never below the
        # cost read from the rest; on the cheapest app covering that within the host-pay rule. Dispatch measures it
        # and refuses it before payment if it still cannot (D3).
        known = cost if reason is None else (sv.bound_cost(size, args) if unmeasured else None)
        bound = _plan_bound(size, raw, measured or {})
        if bound is not None or (unmeasured and known is not None):
            planned = max(bound or 0.0, known or 0.0)
            app, charge = routed_app(cap, entry, planned, False, False, raw, tables.get("size_variants", True),
                                     tables.get("shared"))
            return {"capability": cap, "offered": True, "cost_usd": planned, "charge_usd": charge, "app": app,
                    "quantity": size.get("max"), "tier": tier, "how": "bound", "plan_estimate": True}
        if unmeasured:
            return {"capability": cap, "offered": False, "reason": "size_unknown", "why": "input_unmeasured"}
    if reason == sv.ABOVE_MAX:  # a measured input longer than the largest allowed job: refused even unlimited
        return {"capability": cap, "offered": False, "reason": "size_above_max"}
    if reason is None:
        above_max = sv.request_cost(size, args, measured)[2] == sv.ABOVE_MAX
    if reason is not None:
        # e.g. a duration left to fal ("auto"): offered at the largest job allowed, on the top app.
        cost = sv.bound_cost(size, args)
        if cost is None:
            return {"capability": cap, "offered": False, "reason": "invalid_params", "detail": reason}
        quantity, how, unknown = size.get("max"), "bound", True
    app, charge = routed_app(cap, entry, cost, above_max, unknown, raw, tables.get("size_variants", True),
                               tables.get("shared"))
    return {"capability": cap, "offered": True, "cost_usd": cost, "charge_usd": charge, "app": app,
            "quantity": quantity, "tier": tier, "how": how}


def quote_tier(size: dict, args: dict) -> str | None:
    """The tier the SDK reports, mirroring sdk-service `_quote_tier`: None for a non-scalar value (a bool, a dict),
    else the rates key it matches case-insensitively (`768P`, not `768p`), else the value as a string."""
    tier = (size.get("cost") or {}).get("tier") or {}
    param = tier.get("param")
    if not param:
        return None
    value = args.get(param)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    key = str(value).strip().lower()
    return next((str(name) for name in tier.get("rates") or {} if str(name).strip().lower() == key), str(value))


def _missing_charges(cap: str, remote: dict) -> list[str]:
    """Failures for an offered answer whose charge or app is absent or unusable."""
    out = []
    value = remote.get("charge_usd")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or not value > 0:
        out.append(f"{cap}: the SDK answers an offered item without a usable charge_usd ({value!r})")
    if not isinstance(remote.get("app"), str) or not remote["app"]:
        out.append(f"{cap}: the SDK answers an offered item without app ({remote.get('app')!r})")
    for field in ("charge_expected_usd", "app_max"):
        if field in remote:
            out.append(f"{cap}: the SDK still answers {field}, which the final /quote contract no longer has")
    return out


def compare(item: dict, local: dict, remote: dict | None, *, strict_listed: bool,
            fal: frozenset | set = frozenset()) -> tuple[list[str], list[str]]:
    """(failures, warnings) for one item. `remote` None: offline, only the sample is checked against the table.
    `fal` names the fal models, whose listed price must match; a tool's only warns unless strict_listed."""
    failures, warnings = [], []
    cap = item.get("capability")
    expect_offered = item.get("expect") not in ("unoffered", "refused")  # refused: no price, the SDK must refuse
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
        if local["how"] == "bound" and remote.get("how") == "measured":
            # Only the cost depends on the measured length. The tier is read from the params (and fal's defaults),
            # which this script knows as well as the SDK, so it is compared exactly as on the normal path.
            warnings.append(f"{cap}: measured, not comparable (the SDK measured the input, this script bounds it)")
            if remote.get("tier") != local.get("tier"):
                failures.append(f"{cap}: the SDK reads tier {remote.get('tier')!r}, this release {local.get('tier')!r}")
            # The charges and apps depend on the measured length: only their presence is checked.
            failures.extend(_missing_charges(cap, remote))
            return failures, warnings
        tool = local["how"] == "listed" and cap not in fal  # a tool: cost from the release, charge from the live row
        got = remote.get("cost_usd")
        if (not isinstance(got, (int, float)) or isinstance(got, bool) or not math.isfinite(got)
                or not abs(got - local["cost_usd"]) <= TOLERANCE_USD):  # NaN and inf are never within tolerance
            message = (f"{cap}: the SDK quotes {got!r} ({remote.get('how')}), this release costs it "
                       f"${local['cost_usd']:.6f} ({local['how']})")
            (warnings if tool and not strict_listed else failures).append(message)
        if remote.get("tier") != local.get("tier"):
            failures.append(f"{cap}: the SDK reads tier {remote.get('tier')!r}, this release {local.get('tier')!r}")
        missing = _missing_charges(cap, remote)
        failures.extend(missing)
        if not missing:
            if not abs(remote["charge_usd"] - local["charge_usd"]) <= TOLERANCE_USD:
                message = (f"{cap}: the SDK says charge_usd ${remote['charge_usd']:.6f}, this release "
                           f"${local['charge_usd']:.6f} (app {local['app']})")
                (warnings if tool and not strict_listed else failures).append(message)
            if remote["app"] != local["app"]:
                failures.append(f"{cap}: the SDK says app {remote['app']!r}, this release {local['app']!r}")
        if bool(remote.get("plan_estimate")) != bool(local.get("plan_estimate")):
            failures.append(f"{cap}: the SDK says plan_estimate={remote.get('plan_estimate')!r}, this release "
                            f"{local.get('plan_estimate', False)!r} (an unmeasured input is a plan-time estimate)")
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


# --- the sample, generated from the table ---------------------------------------------------------------------

MEDIA = {"image": "https://example.invalid/lpa-850/input.png", "video": "https://example.invalid/lpa-850/input.mp4",
         "audio": "https://example.invalid/lpa-850/input.mp3"}
TEXT = "A short sample request for the LPA-850 price scorecard."
# Tiers fal offers that the table does not rate: each must come back offered: false.
NEGATIVES = (
    ("flux-3-image-edit", {"resolution": "1.5k"}),
    ("seedance-25-t2v", {"resolution": "1080p", "duration": 5}),
    ("grok-image-2", {"resolution": "1.5k"}),
    ("minimax-h3-t2v", {"resolution": "4K", "duration": 6}),
    ("nano-banana-3", {"resolution": "4K"}),  # was flux-3-t2v 2160p (retired 2026-12-17)
)
UNSIZED_TOOLS = ("ffmpeg-trim",)


def _placeholder(name: str, field: dict):
    kind = next((k for k in ("video", "audio", "voice", "image") if k in name), "image")
    url = MEDIA["audio" if kind == "voice" else kind]
    if name.endswith("_urls") or field.get("type") == "array":
        return [url] if "url" in name or name.endswith("s") else []
    if "url" in name:
        return url
    if field.get("enum"):
        return field["enum"][0]
    if field.get("default") is not None:
        return field["default"]
    if field.get("type") in ("number", "integer"):
        return 1
    if field.get("type") == "boolean":
        return False
    return TEXT


def _base_params(schema: dict) -> dict:
    fields = schema.get("fields") or {}
    return {name: _placeholder(name, fields.get(name) or {}) for name in schema.get("required") or []}


CUSTOM_SIZE = {"width": 1024, "height": 768}


def _tiers(entry: dict, schema: dict) -> list:
    tier = (entry["size"].get("cost") or {}).get("tier")
    if not tier:
        return [None]
    rated = {str(k).strip().lower(): k for k in tier.get("rates") or {}}
    enum = ((schema.get("fields") or {}).get(tier["param"]) or {}).get("enum") or []
    return [v for v in enum if str(v).strip().lower() in rated] or sorted(rated.values())


def _quantities(entry: dict, schema: dict) -> tuple[str, list]:
    """The rule's request parameter and every value worth trying for it, within the model's max."""
    size, rule = entry["size"], entry["size"]["rule"]
    param = rule.get("param")
    param = param[0] if isinstance(param, list) else param
    top = sv._number(size.get("max")) or 15.0
    enum = ((schema.get("fields") or {}).get(param) or {}).get("enum") if param else None
    if enum:
        return param, list(enum)
    if rule["kind"] == "megapixels":  # one image of each whole megapixel count (a custom size, or the square side)
        if rule.get("square_param"):
            return rule["square_param"], [math.ceil(1024 * math.sqrt(k)) for k in range(1, int(top) + 1)]
        return "image_size", [{"width": 1024, "height": 1024 * k} for k in range(1, int(top) + 1)]
    if rule["kind"] == "characters":  # texts of 1, 10 and every 100 characters (the quantity is in thousands), and
        # each rung's own length (a <n>c label: a rung between two hundreds, e.g. eleven-v4-tts--1047c)
        own = {int(v["label"][:-1]) for v in size.get("variants") or [] if re.fullmatch(r"\d+c", v.get("label", ""))}
        counts = sorted({1, 10, *range(100, int(top * 1000) + 1, 100), *(n for n in own if n <= top * 1000)})
        return param, ["x" * n for n in counts]
    if rule["kind"] == "frames":
        return param, list(range(1, int(top * float(rule.get("fps") or 24)) + 1))
    return param, list(range(1, int(top) + 1))


def _complete(entry: dict, schema: dict, params: dict) -> dict:
    """`params` with what its size rule needs to be priced: the measured inputs (bounded by the quote), the text a
    character or token rule counts, and a quantity when the default alone ("auto") cannot be read."""
    size, rule = entry["size"], entry["size"]["rule"]
    params = dict(params)
    fields = schema.get("fields") or {}
    if rule["kind"] in ("input", "sum"):
        for name in [*(rule.get("inputs") or []), *([rule["output_follows"]] if rule.get("output_follows") else [])]:
            params.setdefault(name, _placeholder(name, fields.get(name) or {}))
    names = rule.get("param")
    first = names[0] if isinstance(names, list) else names
    if rule["kind"] in ("characters", "tokens") and isinstance(first, str):
        params.setdefault(first, TEXT)

    def priced(candidate):
        args = sv.inject_defaults(size, sv.fal_arguments(entry, candidate))
        if sv.needs_measuring(size, args):
            return True  # the quote bounds it
        return sv.request_cost(size, args)[2] is None

    if priced(params) or not isinstance(first, str) or first in params:
        return params
    for value in _quantities(entry, schema)[1]:
        if priced({**params, first: value}):
            return {**params, first: value}
    return params


def _rung_items(cap: str, entry: dict, schema: dict, base: dict) -> list[dict]:
    """One item per rung of the ladder: the dearest request whose cheapest covering app is that rung."""
    size = entry["size"]
    tier_param = ((size.get("cost") or {}).get("tier") or {}).get("param")
    param, values = _quantities(entry, schema)
    ladder = sv.ladder(cap, entry)
    best: dict = {}
    tiers = _tiers(entry, schema)
    if tier_param and isinstance((size["cost"]["tier"]).get("custom"), (int, float)):
        tiers = [*tiers, CUSTOM_SIZE]  # a custom size has its own rate, so its own rung (qwen-image-3: 2K)
    options = [{}]  # every combination of the priced options (meshy: texture, rigging, animation; seed3d: 8k texture)
    for o in (size.get("cost") or {}).get("options") or []:
        if isinstance(o.get("when"), bool):
            options = [{**c, o["param"]: v} for c in options for v in (o["when"], not o["when"])]
        elif isinstance(o.get("when"), str):  # the priced value, and the default (not sent)
            options = [*({**c, o["param"]: o["when"]} for c in options), *options]
    item = (size.get("cost") or {}).get("per_item")
    if item:  # billed reference items (minimax-h3-ref2v): none, and the most allowed, which only the top rung covers
        options = [*options, *({**c, item["param"]: [f"https://example.com/ref{k}.png" for k in range(int(item["max"]))]}
                               for c in options)]
    for tier, value, option in ((t, v, o) for t in tiers for v in values for o in options):
        params = {**base, **option, **({param: value} if param else {}),
                  **({tier_param: tier} if tier_param else {})}
        args = sv.inject_defaults(size, sv.fal_arguments(entry, params))
        cost, _, reason = sv.request_cost(size, args)
        if reason is not None:
            continue
        rung = next((name for name, price in ladder if sv.covers(price, cost)), None)
        if rung is not None and (rung not in best or cost > best[rung][0] + sv.EPSILON):
            best[rung] = (cost, params)
    return [{"capability": cap, "params": best[name][1], "note": f"laddered, the top of rung {name}"}
            for name, _ in ladder if name in best]


def _laddered(size: dict) -> bool:
    """A model whose rungs a request can reach by its own parameters: not sized by an input's length."""
    rule = size.get("rule") or {}
    return bool(size.get("variants")) and rule.get("kind") not in ("input", "sum") and not rule.get("inputs")


def generate_sample(models=MODELS, table=TABLE, fal_input=FAL_INPUT) -> dict:
    """_generate_sample at the list rates (size_variants.LIST_CLOCK): the sample never depends on the day it runs."""
    with sv.clock_at(sv.LIST_CLOCK):
        return _generate_sample(models, table, fal_input)


def _generate_sample(models=MODELS, table=TABLE, fal_input=FAL_INPUT) -> dict:
    load = lambda p: json.loads(pathlib.Path(p).read_text())  # noqa: E731
    sized, schemas = load(table)["models"], load(fal_input)["caps"]
    names = load(models)["models"]
    retired = {c for c, r in load(SCHEMAS)["caps"].items() if r.get("status") == "retired"}
    items: list[dict] = []
    for cap in sorted(names):
        if cap in retired:
            continue  # not sold: no item (sdk-service answers retired and names the replacement)
        entry, schema = sized.get(cap), schemas.get(cap) or {}
        base = _base_params(schema)
        if entry is not None and entry.get("offered") is False:
            items.append({"capability": cap, "params": base, "note": f"not offered: {entry.get('offered_why')}",
                          "expect": "unoffered"})
            continue
        if entry is None or entry["size"].get("exception"):
            if not float((names[cap] or {}).get("price") or 0.0) > 0:
                items.append({"capability": cap, "params": base, "note": "no listed price: refused",
                              "expect": "refused"})
            else:
                items.append({"capability": cap, "params": base, "note": "exception model: its listed price"})
            continue
        size = entry["size"]
        tier_param = ((size.get("cost") or {}).get("tier") or {}).get("param")
        if tier_param:
            for tier in _tiers(entry, schema):
                items.append({"capability": cap, "params": _complete(entry, schema, {**base, tier_param: tier}),
                              "note": f"rated tier {tier}"})
            if isinstance(size["cost"]["tier"].get("custom"), (int, float)):
                items.append({"capability": cap, "params": _complete(entry, schema, {**base, tier_param: CUSTOM_SIZE}),
                              "note": "rated custom size"})
            if isinstance(size["cost"]["tier"].get("absent"), (int, float)):
                items.append({"capability": cap, "params": _complete(
                    entry, schema, {k: v for k, v in base.items() if k != tier_param}), "note": "rated absent size"})
        rungs = _rung_items(cap, entry, schema, base) if _laddered(size) else []
        if rungs:
            items.extend(rungs)
        elif not tier_param:  # no rung item can be built (a text or measured length): one sized item
            note = "sized; an input length the quote cannot measure is bounded" if size["rule"]["kind"] in ("input", "sum") \
                else f"sized ({size['rule']['kind']})"
            items.append({"capability": cap, "params": _complete(entry, schema, base), "note": note})
    tools = load(TOOLS)
    tool_schemas = load(HERE / "inputs" / "tool-input-schemas.json")["caps"]
    for name in UNSIZED_TOOLS:
        assert any(t["name"] == name for t in tools), name
        items.append({"capability": name, "params": _base_params(tool_schemas.get(name) or {}),
                      "note": "ffmpeg tool: its listed price"})
    for cap, extra in NEGATIVES:
        items.append({"capability": cap, "params": {**_base_params(schemas.get(cap) or {}), **extra},
                      "note": "fal offers this tier, the table does not rate it", "expect": "unoffered"})
    for item in items:  # sdk-service cannot probe a placeholder: /quote prices it at its bound (a plan-time estimate)
        entry = sized.get(item["capability"])
        if item.get("expect") or entry is None or entry["size"].get("exception"):
            continue
        meta = {k: entry.get(k) for k in CATALOG_ARGS}
        args = sv.inject_defaults(entry["size"], sv.fal_arguments(meta, item["params"]))
        if sv.needs_measuring(entry["size"], args):
            item["unmeasured"] = True
            item["note"] = ((item.get("note") or "") + "; placeholder input: offered at its bound, plan_estimate "
                            "(dispatch refuses it unmeasured; give --media to price it measured)")
    return {"_what": "LPA-850 staging scorecard sample for prices/check_quotes.py, generated by "
                     "`prices/check_quotes.py --generate-sample` from the table; do not edit. Each item is POSTed "
                     "to sdk-service /quote and compared with prices/size_variants.py run here. Items marked "
                     "expect=unoffered or expect=refused must come back offered:false. Media URLs are placeholders: /quote makes "
                     "no fal call, and an input it must measure is offered at its bound (plan_estimate: a plan-time "
                     "price, re-priced when dispatch measures it) unless --media gives a real file and its length.",
            "items": items}


def render_sample(doc: dict) -> str:
    return json.dumps(doc, indent=1) + "\n"



def run(sample: dict, tables: dict, remote: list[dict] | None, *, strict_listed: bool = False,
        out=sys.stdout) -> int:
    items = sample["items"]
    failures, warnings = [], []
    for index, item in enumerate(items):
        local = local_quote(item, tables)
        # None means offline only: online, a missing or null answer is a failure, never a skipped comparison.
        answer = None if remote is None else (remote[index] if index < len(remote) else None)
        if remote is not None and not isinstance(answer, dict):
            f, w = [f"{item['capability']}: the SDK gave no answer for this item ({answer!r})"], []
        else:
            f, w = compare(item, local, answer, strict_listed=strict_listed, fal=tables.get("fal", ()))
        failures += f
        warnings += w
        row = {"capability": item["capability"], "params": item.get("params"), "local": local}
        if remote is not None:
            row["sdk"] = answer
        row["result"] = "FAIL" if f else ("WARN" if w else "ok")
        if not f and any("not comparable" in m for m in w):
            row["result"] = "measured, not comparable"
        print(json.dumps(row, sort_keys=True), file=out)
    for message in warnings:
        print(f"WARN {message}", file=out)
    for message in failures:
        print(f"FAIL {message}", file=out)
    mode = "offline" if remote is None else "online"
    below = sum(1 for item in items if (q := local_quote(item, tables))["offered"] and q["charge_usd"] < q["cost_usd"] - 1e-9)
    print(f"info: {below} offered items have charge_usd below cost_usd (selling unchanged)", file=out)
    print(f"{mode}: {len(items)} items, {len(failures)} failed, {len(warnings)} warnings", file=out)
    return 1 if failures else 0


def parse_media(specs: list[str]) -> dict:
    """{placeholder URL: (real URL, length)} from KIND=URL@LENGTH specs."""
    out = {}
    for spec in specs:
        kind, sep, rest = spec.partition("=")
        url, at, length = rest.rpartition("@")
        if not sep or not at or kind not in MEDIA or not url:
            raise SystemExit(f"--media {spec!r}: expected KIND=URL@LENGTH with KIND one of {sorted(MEDIA)}")
        out[MEDIA[kind]] = (url, float(length))
    return out


def with_media(sample: dict, tables: dict, media: dict) -> dict:
    """The sample with each placeholder in `media` replaced by its real URL. An item that the replaced input sizes
    carries `measured` ({param: length}) and is expected priced; the rest are unchanged."""
    items = []
    for item in sample["items"]:
        params = item.get("params") or {}
        swapped = {k: (media[v][0] if isinstance(v, str) and v in media else v) for k, v in params.items()}
        lengths = {k: media[v][1] for k, v in params.items() if isinstance(v, str) and v in media}
        entry = tables["sized"].get(item.get("capability"))
        new = {**item, "params": swapped}
        if lengths and entry is not None and not entry["size"].get("exception"):
            meta = {k: entry.get(k) for k in CATALOG_ARGS}
            names = sv.needs_measuring(entry["size"], sv.inject_defaults(entry["size"], sv.fal_arguments(meta, swapped)))
            if names and all(n in lengths for n in names):
                new["measured"] = {n: lengths[n] for n in names}
                new.pop("unmeasured", None)  # priced on the given length, not at its bound
        items.append(new)
    return {**sample, "items": items}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sample", type=pathlib.Path, help="read this sample or export to it with --generate-sample")
    parser.add_argument("--sdk", help="sdk-service base URL, e.g. https://sdk.staging.example")
    parser.add_argument("--offline", action="store_true", help="print the local costs only; no network")
    parser.add_argument("--strict-listed", action="store_true", help="fail, not warn, on a listed-price difference")
    parser.add_argument("--generate-sample", action="store_true", help="export the generated sample (default: build/scorecard-sample.json)")
    parser.add_argument("--check", action="store_true", help="with --generate-sample: fail if the sample is stale")
    parser.add_argument("--size-variants", default="all", help="mirror the stack's LR_SIZE_VARIANTS: all (default), "
                        "a comma list of sized models, or @file; a model outside it charges its base app")
    parser.add_argument("--media", action="append", default=[], metavar="KIND=URL@LENGTH",
                        help="replace the placeholder KIND (image, video, audio) with a real URL whose measured length "
                             "(seconds, or megapixels for an image) is LENGTH: items it sizes are then priced, not "
                             "refused; repeatable")
    parser.add_argument("--bearer-env", help="name of an env var holding a bearer token for the SDK, if it needs one")
    args = parser.parse_args(argv)
    if args.generate_sample:
        want = render_sample(generate_sample())
        path = args.sample or SAMPLE_EXPORT
        current = path.read_text() if path.exists() else ""
        if current == want:
            return 0
        if args.check:
            print(f"{path} is missing or stale. Rerun this command without --check.", file=sys.stderr)
            return 1
        if args.sample is None:
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(want)
        return 0
    if not args.offline and not args.sdk:
        parser.error("give --sdk <url>, or --offline")
    sample = json.loads(args.sample.read_text()) if args.sample is not None else generate_sample()
    tables = load_tables(size_variants=parse_size_variants(args.size_variants))
    if args.media:
        sample = with_media(sample, tables, parse_media(args.media))
    remote = None
    if not args.offline:
        bearer = os.environ.get(args.bearer_env, "") if args.bearer_env else None
        remote = post_quotes(args.sdk, sample["items"], bearer or None)
    return run(sample, tables, remote, strict_listed=args.strict_listed)


if __name__ == "__main__":
    sys.exit(main())
