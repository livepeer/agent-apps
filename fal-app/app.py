#!/usr/bin/env python3
"""Persistent Fal runner: one fixed-price capability per catalog entry.

App requests admit in-memory jobs with SDK heartbeat leases. App endpoints
submit one generation and expose progress and results. App stop and lease
expiry tear down local work and cancel unfinished Fal requests.
FAL_KEY/FAL_API_KEY authenticate Fal. LR_PRICE_OVERRIDE replaces catalog prices.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import pathlib
import re
import socket
import threading
import time
from typing import Any

import fal_client
from aiohttp import web

from livepeer_live_runner.routes import SESSIONS_KEY, add_routes, submit_request
from livepeer_live_runner.sessions import Result, Sessions

import media_probe
import net_guard
import size_variants

APP_ID = "storyboard/fal-app"
# Per-model apps are advertised as storyboard/fal-<cap>, which is exactly what
# lr_offerings.fal_app_for() builds SDK-side, so the offerings table needs no
# per-deployment override once the catalog is in use.
APP_PREFIX = "storyboard/fal-"
# The shared price-step apps (LPA-819 design d2): storyboard/falpay-c<cents>, one fixed price each, open to every
# offered model the catalog's "shared" block lists. The job's model is named in the payload's SHARED_FIELD
# ("capability": the model's catalog key, e.g. "ltx-q-i2v"); sdk-service sends it, and sends a job there only when this
# host also advertises storyboard/fal-<capability>. The runner then prices the job with that model's own cost function
# and guard at the shared app's price (shared_refusal). Not under APP_PREFIX: older sdk-service and federation code
# that reads a model name out of storyboard/fal-<name> skips these.
SHARED_APP_PREFIX = size_variants.SHARED_APP_PREFIX
SHARED_FIELD = size_variants.SHARED_CAPABILITY_FIELD
RUNNER_KEY = web.AppKey("runner", object)
_MODELS_DEFAULT = pathlib.Path(__file__).with_name("models.json")


def _load_models(path: str | pathlib.Path, *, required: bool = False) -> dict:
    """Load a model catalog, requiring every entry when an operator supplies the path."""
    try:
        doc = json.loads(pathlib.Path(path).read_text())
        models = doc.get("models") if isinstance(doc, dict) else None
        if not isinstance(models, dict) or not models:
            raise ValueError("expected a nonempty 'models' object")
        valid = {
            name: row
            for name, row in models.items()
            if isinstance(row, dict)
            and isinstance(row.get("model_id"), str)
            and row["model_id"].strip()
        }
        if required:
            if len(valid) != len(models):
                raise ValueError("each model needs a nonempty string 'model_id'")
            for name, row in valid.items():
                price = row.get("price", 0)
                capacity = row.get("capacity", 1)
                if type(price) not in (int, float) or not 0 <= price < math.inf:
                    raise ValueError(f"{name}: price must be a finite nonnegative number")
                if type(capacity) is not int or capacity < 0:
                    raise ValueError(f"{name}: capacity must be a nonnegative integer")
    except (OSError, ValueError) as exc:
        if required:
            raise SystemExit(f"Invalid model catalog at {path}: {exc}") from None
        log.warning("no model catalog at %s (%s); using the shared app", path, exc)
        return {}
    active = {name: row for name, row in valid.items() if row.get("capacity") != 0}
    if valid and not active:
        raise SystemExit(f"Invalid model catalog at {path}: all models have zero capacity")
    return active


def load_shared(path: str | pathlib.Path) -> dict:
    """The catalog's "shared" block (the shared price-step apps, LPA-819 d2), or {} when it has none or cannot be
    read: a host then registers no shared app and never gets a shared job."""
    try:
        doc = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}
    block = doc.get("shared") if isinstance(doc, dict) else None
    return block if isinstance(block, dict) else {}


def app_id_for(name: str | None, meta: dict | None) -> str:
    """The app id a catalog entry registers as: storyboard/fal-<name>, or for a shared app storyboard/<name>
    (storyboard/falpay-c<cents>); APP_ID for the catalog-less shared fallback."""
    if not name:
        return APP_ID
    if isinstance(meta, dict) and meta.get("shared_tier"):
        return meta["shared_tier"]["app_id"]
    return APP_PREFIX + name
# fal i2v / edit models take the source image under this input key. A model whose
# API wants a different name -- or a LIST -- overrides it per entry in
# models.json with `source_key` / `source_is_list`; see build_input.
SOURCE_KEY = "image_url"

log = logging.getLogger("fal-app")

def size_variant_selection(raw: str | None = None):
    """FAL_SIZE_VARIANTS: None = off; True = every sized model ("1"/"true"/"yes"/"all"); else the set of listed caps."""
    value = (os.getenv("FAL_SIZE_VARIANTS", "") if raw is None else raw).strip().lower()
    if value in ("", "0", "false", "no", "off"):
        return None
    if value in ("1", "true", "yes", "all"):
        return True
    return {c.strip() for c in value.split(",") if c.strip()}


def size_variants_enabled() -> bool:
    """FAL_SIZE_VARIANTS=1|all registers each model's size variants (models.json `size`) and checks request sizes
    (LPA-819); a comma list of capability names does so for those models only. Off by default: off, the app
    registers and runs exactly what it did before."""
    return bool(size_variant_selection())


def with_variants(catalog: dict, only=None) -> dict:
    """The catalog plus one entry per size variant its models declare under `size` (LPA-819).

    Each variant is the base model at one fixed price; sdk-service routes a request to the cheapest variant whose
    price covers fal's cost of it (size_variants.request_cost). Every entry of a selected model (base and variants)
    is marked `sized`: build_input then sends fal's default for each priced parameter the request leaves out, so
    fal renders exactly what was priced. A variant entry carries `variant_of` and `variant` so the runner can refuse
    a request its price does not cover. A model whose `size` block is malformed keeps its base app and gets no
    variant, loudly."""
    out = dict(catalog)
    if isinstance(only, (set, frozenset)):
        unknown = sorted(c for c in only if not isinstance(catalog.get(c), dict) or "size" not in catalog[c])
        if unknown:
            log.warning("FAL_SIZE_VARIANTS names no sized model, ignored: %s", ", ".join(unknown))
    for cap, base in catalog.items():
        if isinstance(only, (set, frozenset)) and cap not in only:
            continue
        if not isinstance(base, dict) or not isinstance(base.get("size"), dict) or base["size"].get("exception"):
            continue  # an exception model (no provable cost) keeps today's base app, unchanged
        try:
            variants = size_variants.variants_of(cap, base)
        except (KeyError, TypeError, ValueError) as exc:
            log.error("size variants for %s skipped: malformed size block (%s)", cap, exc)
            continue
        out[cap] = {**base, "sized": True}
        top = max((v["price"] for v in variants), default=None)
        for v in variants:
            if v["name"] in catalog:
                log.error("size variant %s skipped: a model has that name", v["name"])
                continue
            out[v["name"]] = {**base, "sized": True, "price": v["price"], "variant_of": cap, "variant": v,
                              "variant_top": v["price"] == top}
    return out


def with_shared(catalog: dict, shared: dict | None, serves=None, *, always: bool = False) -> dict:
    """The catalog plus one entry per shared price-step app (LPA-819 d2), when the "shared" block lists any model
    this catalog runs. Each shared entry carries its tier (`shared_tier`: name, app id, price), its price, a
    capacity (the largest of its models': the per-model limit is enforced across all apps by ModelSlots), and
    `shared_models`: the base entries of the models it may run, the listed ones this host has (not capacity 0, with a
    size block that is not an exception). A model the block does not list, or this host does not have, is refused
    on a shared app before fal is called. A host whose catalog lists none registers no shared app.

    `serves` (a set of capabilities, None: all) narrows the models to those this host serves (an LCC host: the models
    its operator kept in fal.toml, LR_FAL_MODELS). `always`: register the shared apps even with no model (each then
    refuses every job), for a host whose route list names them."""
    shared = shared if isinstance(shared, dict) else {}
    models = {}
    for cap in shared.get("models") or []:
        if serves is not None and cap not in serves:
            continue
        base = catalog.get(cap)
        size = base.get("size") if isinstance(base, dict) else None
        if isinstance(size, dict) and not size.get("exception") and base.get("capacity") != 0 and "variant" not in base:
            models[cap] = base
    if not models and not always:
        return dict(catalog)
    out = dict(catalog)
    capacity = max([int(m.get("capacity", 1)) for m in models.values()] or [0])
    prefix = shared.get("app_prefix", "storyboard/")
    for tier in shared.get("apps") or []:
        name, price = tier.get("name"), tier.get("price")
        app_id = f"{prefix}{name}"
        if not isinstance(name, str) or not size_variants.is_shared_app(app_id) or type(price) not in (int, float) \
                or not 0 < price < math.inf:
            log.error("shared app %r skipped: malformed tier", tier)
            continue
        if name in out:
            log.error("shared app %s skipped: a model has that name", name)
            continue
        out[name] = {"shared_tier": {"name": name, "app_id": app_id, "price": float(price)}, "price": float(price),
                     "capacity": capacity, "shared_models": models}
    return out


def shared_job_meta(meta: dict, payload: Any) -> tuple[dict | None, dict | None]:
    """(the catalog entry a job on a shared app runs as, None), or (None, the refusal body). The model is the
    payload's SHARED_FIELD; it must be one of the shared app's models (listed in the release's shared block and
    offered on this host) and the payload's model_id must be its fal endpoint. The entry is that model's base entry
    at the shared app's price, `sized` (fal's defaults are sent, so fal renders what is priced), with the tier kept
    as `shared_tier` (the price guard then refuses an unknown size outright: shared_refusal)."""
    tier = meta["shared_tier"]
    cap = payload.get(SHARED_FIELD) if isinstance(payload, dict) else None
    why = None
    if not isinstance(cap, str) or not cap.strip():
        why = f"{SHARED_FIELD} is required on a shared app"
    elif cap not in (meta.get("shared_models") or {}):
        why = f"{SHARED_FIELD} {cap!r} is not offered on this host"
    if why is not None:
        log.info("shared app refused app=%s capability=%r reason=%s", tier["app_id"], cap, why)
        return None, {"error": f"request refused before it reached the provider: {why}", "code": "shared_refused",
                      "app": tier["app_id"], "capability": cap if isinstance(cap, str) else None, "reason": why}
    base = meta["shared_models"][cap]
    job = {k: v for k, v in base.items() if k not in ("variant", "variant_of", "variant_top", "managed_variant",
                                                       "main_size")}
    # The registration's price, as advertised and paid (LR_PRICE_OVERRIDE included: create_app), not the tier's.
    price = float(meta.get("price", tier["price"]))
    return {**job, "sized": True, "price": price, "shared_tier": tier, "capability": cap}, None


def _fmt(value) -> str:
    return "unknown" if value is None else f"{value:g}"


def size_refusal(meta: dict, payload: dict) -> dict | None:
    """None when the request may run on this registration; else the 413 body. Also logs the request's fal cost.

    The cost is worked out on the fal arguments the job will send (build_input: catalog defaults, fal's injected
    defaults and fixed arguments applied), so what is checked is what fal bills.

    A VARIANT refuses, before anything reaches fal (nothing is billed), a request its price does not cover, or one
    whose cost cannot be worked out (an unpriced tier, a size above the limit, an unreadable size). Exceptions: a
    size set by an input file's length, which only sdk-service measures; and the model's TOP variant, where
    sdk-service sends jobs of unknown size or above every price (no job that runs today is refused): those run,
    logged. An unpriced tier is refused everywhere but the base. A PHASE-1 app name also runs every job main's
    phase-1 check accepts (an sdk-service not yet refreshed routes by that check, and nothing it sends may be
    refused after payment): when its cost is above the price it is logged `size under price`.
    The BASE app never refuses (LPA-819 W4): sdk-service routes a request it cannot pay to a variant or refuses it,
    so a job here above the base price is a routing gap. It runs and is logged as `size over base`."""
    size = meta.get("size")
    if not isinstance(size, dict) or size.get("exception"):
        return None
    try:
        args = build_input(payload, meta)
        cost, quantity, reason = size_variants.request_cost(size, args)
    except Exception:  # noqa: BLE001 - sizing must never fail a job by itself; a variant refuses below
        log.exception("size of %s could not be worked out", meta.get("model_id"))
        cost, quantity, reason, args = None, None, size_variants.UNKNOWN, {}
    price = float(meta.get("price") or 0.0)
    variant = meta.get("variant")
    if variant:
        unmeasured = reason == size_variants.UNKNOWN and bool(size_variants.needs_measuring(size, args))
        top = bool(meta.get("variant_top")) and reason != size_variants.UNPRICED
        covered = reason is None and size_variants.covers(price, cost)
        phase1 = False
        if not covered and "phase1_max" in variant:
            try:
                phase1 = size_variants.phase1_accepts(size, variant, build_input(payload, {**meta, "sized": False}))
            except Exception:  # noqa: BLE001 - the phase-1 check is best effort; the cost check stands
                log.exception("phase-1 size check of %s failed", variant["name"])
        if phase1:
            log.warning("size under price variant=%s price=%g cost=%s quantity=%s reason=%s", variant["name"],
                        price, _fmt(cost), _fmt(quantity), reason or "cost above price")
        ok = unmeasured or top or covered or phase1
        log.info("size variant=%s price=%g cost=%s quantity=%s reason=%s fits=%s", variant["name"], price,
                 _fmt(cost), _fmt(quantity), reason or ("input_unmeasured" if unmeasured else "-"), ok)
        if top and not covered and not phase1:
            log.warning("size over top variant=%s price=%g cost=%s quantity=%s reason=%s", variant["name"], price,
                        _fmt(cost), _fmt(quantity), reason or "cost above price")
        if ok:
            return None
        return {"error": f"request costs more than this offering pays: {reason or 'cost above price'}",
                "model_id": meta.get("model_id"), "code": "size_above_variant", "variant": variant["name"],
                "price": price, "cost": cost, "quantity": quantity, "reason": reason}
    log.info("size base=%s price=%g cost=%s quantity=%s base_max=%g", meta.get("model_id"), price, _fmt(cost),
             _fmt(quantity), float(size.get("base_max") or 0))
    if reason is not None or not size_variants.covers(price, cost):
        log.warning("size over base model=%s price=%g cost=%s quantity=%s reason=%s", meta.get("model_id"), price,
                    _fmt(cost), _fmt(quantity), reason or "cost above price")
    return None


class SizeAboveVariant(web.HTTPClientError):
    status_code = 413


def size_checked(meta: dict) -> bool:
    """Whether a job on this registration gets the phase-2 size check (size_refusal): when FAL_SIZE_VARIANTS is on
    (the fleet; exactly simple-infra's phase-2 runner), or for an entry marked `sized`. Managed variants of
    paused bases use `managed_size_refusal` even when they inject priced defaults."""
    return size_variants_enabled() or bool(meta.get("sized"))


MAIN_SIZES_FILE = pathlib.Path(__file__).with_name("lcc-main-sizes.json")


def never_runs_on_lcc(size: dict, variant: dict) -> bool:
    """A variant new in phase 2 whose size is an input file's length (rule `input` or `sum`, or a length read from
    an input, as sonilo-v2m's `inputs`): an LCC host cannot measure it, so main's check refuses every request. It is
    not listed or registered there (runtime-app/generate.py applies the same rule)."""
    rule = size.get("rule") or {}
    return (rule.get("kind") in ("input", "sum") or bool(rule.get("inputs"))) and "phase1_max" not in variant


def legacy_maxes(size: dict) -> dict[str, float]:
    """{label: max} for a size block in agent-apps main's own format (a catalog from --models / LR_MODELS_FILE): a
    `rule` and variants with `max`, but no phase-2 `cost` block and no `phase1_max`. {} for any other block."""
    if "cost" in size or "phase1_rule" in size or not isinstance(size.get("rule"), dict):
        return {}
    out = {}
    for v in size.get("variants") or []:
        if isinstance(v, dict) and "phase1_max" not in v and size_variants._number(v.get("max")) is not None:
            out[v.get("label")] = float(v["max"])
    return out


def managed_variants(catalog: dict, main_sizes: dict | None = None) -> dict:
    """The catalog an LCC host serves with FAL_SIZE_VARIANTS unset (the Control Center runtime, and the standalone
    image): the base entries as on agent-apps main (not size-checked, no fal default injected; a model main sized
    carries main's size block as `main_size`, for main's `size base=` log line), plus one entry per size variant,
    marked `managed_variant`, which managed_size_refusal checks with main's semantics. A variant that can never run
    on such a host (never_runs_on_lcc) is left out. Owner decision 2026-12-15 (LPA-850): PR 1 does not change what
    LCC operators pay."""
    if main_sizes is None:
        main_sizes = json.loads(MAIN_SIZES_FILE.read_text())["models"] if MAIN_SIZES_FILE.exists() else {}
    out = {cap: ({**meta, "main_size": main_sizes[cap]} if cap in main_sizes and isinstance(meta, dict) else meta)
           for cap, meta in catalog.items()}
    for cap, base in catalog.items():
        if not isinstance(base, dict) or not isinstance(base.get("size"), dict) or base["size"].get("exception"):
            continue
        try:
            variants = size_variants.variants_of(cap, base)
        except (KeyError, TypeError, ValueError) as exc:
            log.error("size variants for %s skipped: malformed size block (%s)", cap, exc)
            continue
        legacy = legacy_maxes(base["size"])
        if legacy:  # main's own block: its rule and each variant's max are main's check, kept as phase-1 terms
            base = {**base, "size": {**base["size"], "phase1_rule": base["size"]["rule"]}}
        if base.get("managed_base_paused"):
            base = {**base, "sized": True}  # Send the same defaults used to price the variant.
        for v in variants:
            if v["name"] in catalog:
                log.error("size variant %s skipped: a model has that name", v["name"])
                continue
            if v["label"] in legacy:
                v = {**v, "phase1_max": legacy[v["label"]]}
            if never_runs_on_lcc(base["size"], v):
                continue
            out[v["name"]] = {**base, "price": v["price"], "variant_of": cap, "variant": v, "managed_variant": True}
    return out


def _covered_quantity(size: dict, args: dict, price: float) -> float | None:
    """The largest quantity of this request (its other arguments as sent) whose fal cost `price` covers: the
    variant's `max` in main's terms. None when no quantity is covered or the cost cannot be worked out."""
    def cost(q):
        c, _, reason = size_variants.request_cost(size, args, quantity=q, limits=False)
        return None if reason is not None else c

    low_cost = cost(0.0)
    if low_cost is None or not size_variants.covers(price, low_cost):
        return None
    low, high = 0.0, max(float(size.get("max") or 0.0), 1.0)
    while (c := cost(high)) is not None and size_variants.covers(price, c) and high < 1e9:
        low, high = high, high * 2
    for _ in range(80):
        mid = (low + high) / 2
        c = cost(mid)
        if c is not None and size_variants.covers(price, c):
            low = mid
        else:
            high = mid
    return round(low, 6)


def main_base_log(meta: dict, payload: dict) -> None:
    """agent-apps main's base-app branch of size_refusal, byte for byte in effect: build the fal arguments, then log
    the request's size by main's rule (size_phase1 is main's size_variants.py). Logging only; never refuses."""
    size = meta.get("main_size")
    if not size:
        return
    args = build_input(payload, meta)
    try:  # the base app only logs its job's size: that must never fail a job main would have run
        import size_phase1

        quantity = size_phase1.request_quantity(size.get("rule") or {}, args)
        log.info("size base=%s quantity=%s base_max=%g", meta.get("model_id"),
                 "unknown" if quantity is None else f"{quantity:g}", size.get("base_max", 0))
    except Exception:  # noqa: BLE001
        log.exception("size base=%s could not be worked out", meta.get("model_id"))


def managed_size_refusal(meta: dict, payload: dict) -> dict | None:
    """A Control Center variant with FAL_SIZE_VARIANTS unset: main's check (agent-apps 6e8f523 size_refusal). None
    when the request fits; else main's 413 body. Unknown size, an unrated tier, or a size above the variant's max is
    refused, on the top variant and on an input-length variant too (no exceptions, as on main).

    A variant main also served (it has `phase1_max`) runs main's own check, size_phase1 (main's size_variants.py,
    byte for byte), on main's rule. A variant new in phase 2 has no quantity max: its max is the largest quantity
    its price covers at the request's other arguments, and the request must cost no more than its price."""
    size, variant = meta.get("size") or {}, meta["variant"]
    args = build_input(payload, meta)
    rule = size.get("phase1_rule")
    if "phase1_max" in variant and isinstance(rule, dict):
        import size_phase1

        limit = float(variant["phase1_max"])
        ok, quantity, reason = size_phase1.check({"rule": rule}, {**variant, "max": limit}, args)
    else:
        price = float(meta.get("price") or 0.0)
        cost, quantity, why = size_variants.request_cost(size, args)
        limit = _covered_quantity(size, args, price)
        top = size_variants._number(size.get("max"))
        if top is not None and (limit is None or limit > top):
            limit = top  # the model's own max bounds the variant too (ABOVE_MAX)
        ok = why is None and size_variants.covers(price, cost)
        if why == size_variants.UNPRICED:
            tier = (size.get("cost") or {}).get("tier") or {}
            quantity, reason = None, f"{tier.get('param')} must be one of {sorted(tier.get('rates') or {})} on this variant"
        elif why == size_variants.UNKNOWN or (why is not None and quantity is None):
            quantity, reason = None, "the request size cannot be worked out"
        elif not ok:
            reason = f"the request is {quantity:g} units, above this variant's {_fmt(limit)}"
        else:
            reason = ""
    log.info("size variant=%s max=%s quantity=%s fits=%s", variant["name"], _fmt(limit), _fmt(quantity), ok)
    if ok:
        return None
    return {"error": f"request too large for this offering: {reason}", "model_id": meta.get("model_id"),
            "code": "size_above_variant", "variant": variant["name"], "max": limit, "quantity": quantity}


# The provider queue can hold a request for many minutes before it starts
# (measured 2026-09-26: fal-ai/bernini-r/text-to-video waited up to ~11 min at
# fal, one request at a time, while every other endpoint started in 0s). The
# SDK stops waiting at 600s, but fal kept the request, rendered it and BILLED it
# a minute later — a paid, discarded render every time. fal's server-side start
# timeout (X-Fal-Request-Timeout) cancels a request that has not STARTED within
# N seconds, before any processing, so it is never billed; the caller gets a
# clean, retryable refusal instead of a hang. It must stay well below the SDK's
# 600s wall so the refusal arrives while someone is still listening.
def _env_seconds(name: str, default: float | None, minimum: float) -> float | None:
    """A seconds setting, validated at import so a bad value fails the boot
    loudly instead of turning every call into a silent 502. Empty/unset → default."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError as exc:
        raise SystemExit(f"{name}={raw!r} is not a number of seconds") from exc
    if not math.isfinite(v) or v <= minimum:
        raise SystemExit(f"{name}={raw!r} must be > {minimum}s")
    return v


START_TIMEOUT_S: float = _env_seconds("LR_FAL_START_TIMEOUT_S", 240.0, 1.0)  # type: ignore[assignment]
# LPA-527: how long fal keeps a result on its CDN. Unset, fal applies an account default it does not publish
# ("at least 7 days"), and the SDK falls back to that URL whenever it cannot copy a result into the fleet's own
# bucket. 30 days matches the fleet's tool-output bucket. fal reads it per request from this header.
OUTPUT_TTL_S: int = int(_env_seconds("FAL_OUTPUT_TTL_S", 2_592_000.0, 86_399.0))  # type: ignore[arg-type]
OBJECT_LIFECYCLE_HEADERS: dict[str, str] = {
    "X-Fal-Object-Lifecycle-Preference": json.dumps({"expiration_duration_seconds": OUTPUT_TTL_S}),
}
# LPA-506 (staging 2026-11-15, fal request 01a1dcb2-87e6-75a3-b093-cd9b88849452): fal polled 202 for 20.5 min,
# then answered the result with its start-timeout 504, and billed the render. fal retries queued requests on its own
# server errors and re-queues them, so a request can run (and bill) and still end in a start-timeout 504 later.
# Such a 504 is "nothing ran" only when fal never reported the request in progress AND it came inside the start
# deadline (plus this grace for polling and submit latency). Otherwise it ran at the provider.
START_TIMEOUT_GRACE_S = 60.0
# LPA-506 run 2 (staging 2026-11-15, fal request 01a1dd10-9cc9-7af0-b3aa-b4cfa100e80a): Wan sat Queued for 241 s and
# the 240 s default cut it. The network pays its fixed per-call price when a session is reserved, so the Agent's retry
# paid it twice. A model whose provider queue is known to be long carries its own `start_timeout_s` in models.json.
# The SDK cuts the Live Runner hop at max(600, timeout), so a per-model value is capped to leave room to render.
MAX_MODEL_START_TIMEOUT_S = 560.0


def start_timeout_for(model_id: str, meta: dict) -> float | None:
    """The provider start deadline for one request: trainers keep the client timeout; a model may wait longer in the
    provider queue (models.json `start_timeout_s`, 1..MAX_MODEL_START_TIMEOUT_S); anything else gets START_TIMEOUT_S."""
    if is_trainer(model_id):
        return CLIENT_TIMEOUT_S
    v = meta.get("start_timeout_s")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 1 <= v <= MAX_MODEL_START_TIMEOUT_S:
        return float(v)
    if v is not None:
        log.error("start_timeout_s=%r for %s is not a number of seconds in 1..%.0f; using %.0fs",
                  v, model_id, MAX_MODEL_START_TIMEOUT_S, START_TIMEOUT_S)
    return START_TIMEOUT_S
# Total client-side wall time for one queued fal call (subscribe_async's
# `client_timeout`, including queue wait; on expiry fal-client sends a cancel).
# UNSET by default = no ceiling: LoRA trainers go through this same handler for
# up to an hour (the SDK's LR hop waits max(600, req.timeout), storyboard asks
# 3600s), and the queue path polls with short requests, so waiting indefinitely
# holds no silent connection. If set, fal-client also uses it as the start
# timeout for trainers (which otherwise have none).
CLIENT_TIMEOUT_S: float | None = _env_seconds("LR_FAL_CLIENT_TIMEOUT_S", None, 1.0)

# LoRA trainers are exempt from the start timeout: their fal capacity is 1, a
# slow start is normal, and they are long-running jobs whose callers wait up to
# an hour — a queue refusal would lose a job that used to succeed.
_TRAINER_RE = re.compile(r"train(?:er|ing)")


def price_override() -> float | None:
    """LR_PRICE_OVERRIDE (a price per call, USD): advertise it for EVERY capability.

    Unset or empty = each capability keeps the price from models.json (the legacy
    behaviour). A bad value fails the boot loudly rather than advertising a wrong price.
    """
    raw = os.getenv("LR_PRICE_OVERRIDE", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(f"LR_PRICE_OVERRIDE={raw!r} is not a number") from exc
    if not value >= 0 or value == float("inf"):
        raise SystemExit(f"LR_PRICE_OVERRIDE={raw!r} must be a finite number >= 0")
    return value


def effective_price(meta: dict, default: float, override: float | None) -> float:
    """The price to advertise: the override if set, else the catalog price, else default."""
    if override is not None:
        return override
    return meta.get("price", default)


def capacity_overrides(raw: str | None) -> dict[str, int]:
    """LR_CAPACITY_OVERRIDES -> {capability: capacity} (pure). Empty, unset or unparseable -> {}.

    The stack's per-capability capacity ceiling, advertised instead of the models.json value, so
    capacity changes without an image rebuild. A bad entry is dropped with an error, never guessed."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        log.error("LR_CAPACITY_OVERRIDES is not JSON; capacity overrides DISABLED")
        return {}
    if not isinstance(data, dict):
        log.error("LR_CAPACITY_OVERRIDES must be an object; capacity overrides DISABLED")
        return {}
    out: dict[str, int] = {}
    for cap, n in data.items():
        if isinstance(cap, str) and isinstance(n, int) and not isinstance(n, bool) and n >= 0:
            out[cap] = n  # 0 turns the capability off on this host: its apps, and the shared apps, refuse it
        else:
            log.error("LR_CAPACITY_OVERRIDES: ignoring %r=%r (need an integer >= 0)", cap, n)
    return out


def effective_capacity(name: str | None, meta: dict, default: int, overrides: dict[str, int]) -> int:
    """The capacity to advertise: the stack's override, else the catalog value, else default."""
    if name is not None and name in overrides:
        return overrides[name]
    return int(meta.get("capacity", default))


def with_capacities(catalog: dict, default: int, overrides: dict[str, int]) -> dict:
    """The catalog at each model's effective capacity (LR_CAPACITY_OVERRIDES, else models.json, else `default`): a
    base entry and its variants carry it, and each shared app's models are those with an effective capacity above 0,
    the app advertising the largest of theirs (0, refusing every job, when none is left)."""
    out = {}
    for name, meta in (catalog or {}).items():
        key = model_key(name, meta) if isinstance(meta, dict) else None
        if key is not None and not meta.get("shared_tier"):
            base = (catalog.get(key) if key != name else meta) or meta
            meta = {**meta, "capacity": effective_capacity(key, base, default, overrides)}
        out[name] = meta
    for name, meta in out.items():
        if isinstance(meta, dict) and meta.get("shared_tier"):
            models = {cap: out[cap] for cap in meta.get("shared_models") or {}
                      if isinstance(out.get(cap), dict) and int(out[cap].get("capacity", 0)) > 0}
            out[name] = {**meta, "shared_models": models,
                         "capacity": max([int(m["capacity"]) for m in models.values()] or [0])}
    return out


def is_trainer(model_id: str) -> bool:
    """A LoRA-trainer endpoint (pure): fal ids like fal-ai/flux-lora-fast-training."""
    return bool(_TRAINER_RE.search(model_id or ""))


# Seconds between queue status polls. Each poll is a short request, so no
# connection sits silent while a render waits or runs (see _handle_generate).
QUEUE_POLL_INTERVAL_S = 1.0


# LPA-855 M4: a cap whose fal cost has no per-request bound in its arguments alone (Nano Banana 3 bills tokens; HappyWan
# bills extra reference videos) carries a `guard` in models.json. Each key closes one way a job could cost more than
# the app it runs on is paid (owner: never under pay a host, never over charge a user):
#   app_tier           the tier parameter is set to the app's own value (the base app: fal's default; a variant: the
#                      dearest tier its price covers), so a job never renders a dearer tier than it paid for
#   require            {param: value}: any other value is refused (e.g. num_images 1)
#   reject             parameters that must be absent (billed media the price does not cover)
#   max_text_chars     {params, max}: the characters (Unicode code points, as JSON Schema maxLength counts them)
#                      of these text parameters together. prices/build_schemas.py writes the same limit into
#                      schemas.json, so the Agent refuses a longer text at plan time, before any charge (S38c)
#   max_items          {params, max}: the URLs in these parameters together (references plus mask)
#   one_output         log an alert when fal returns other than one image
#   poll_after_timeout after the client deadline, keep polling the SAME request id (never resubmit) for
#                      FAL_POLL_AFTER_TIMEOUT_S
#   cost_alert         {ratio, usd_per_million_tokens}: log each job's fal cost next to the app price; alert above
#                      ratio x price
FAL_POLL_AFTER_TIMEOUT_S = float(os.getenv("FAL_POLL_AFTER_TIMEOUT_S", "600"))


def _guard(meta: dict | None) -> dict:
    g = (meta or {}).get("guard")
    return g if isinstance(g, dict) else {}


def app_tier(meta: dict | None) -> tuple[str, Any] | None:
    """(tier parameter, the app's own value) for a guard with `app_tier`, else None."""
    param = _guard(meta).get("app_tier")
    size = (meta or {}).get("size")
    if not isinstance(param, str) or not isinstance(size, dict):
        return None
    rates = (((size.get("cost") or {}).get("tier") or {}).get("rates")) or {}
    if not meta.get("variant"):
        return param, (size.get("defaults") or {}).get(param)
    price = float(meta.get("price") or 0.0)
    covered = [(rate, value) for value, rate in rates.items() if size_variants.covers(price, float(rate))]
    if not covered:
        return param, (size.get("defaults") or {}).get(param)
    return param, max(covered, key=lambda c: c[0])[1]


def _urls(value: Any) -> int:
    if isinstance(value, str):
        return 1 if value else 0
    if isinstance(value, list):
        return len(value)
    return 0 if value is None else 1


def fps_guard_refusal(meta: dict, payload: dict) -> dict | None:
    """A frame rate above fal's largest (size_variants.fps_refusal) on a model priced by frames (cosmos, wan-2.2 LoRA,
    ltx): refused before fal, in every guard mode, so a job never renders more frames than its price covers."""
    size = meta.get("size") if isinstance(meta, dict) else None
    rule = size.get("rule") if isinstance(size, dict) else None
    if not isinstance(rule, dict) or not rule.get("fps") or not isinstance(payload, dict):
        return None
    try:
        args = fal_input(payload, meta)
    except Exception:  # noqa: BLE001 - the size checks refuse an unreadable request
        return None
    if size_variants.fps_refusal(rule, args) is None:
        return None
    name = rule.get("fps_param", "frames_per_second")
    why = f"{name} is above {size_variants._fps_max(rule):g}"
    log.info("guard refused model=%s reason=%s", meta.get("model_id"), why)
    return {"error": f"request refused before it reached the provider: {why}", "model_id": meta.get("model_id"),
            "code": "guard_refused", "reason": why}


def guard_refusal(meta: dict, payload: dict) -> dict | None:
    """None when the job may run; else the 422 body (refused before fal: nothing is billed)."""
    if (refusal := fps_guard_refusal(meta, payload)) is not None:
        return refusal
    guard = _guard(meta)
    if not guard:
        return None
    args = fal_input(payload, meta)
    why = None
    for name in guard.get("reject") or []:
        if args.get(name) not in (None, "", []):
            why = f"{name} is not offered on this capability"
            break
    if why is None:
        for name, want in (guard.get("require") or {}).items():
            got = args.get(name, want)
            # A JSON number equal to want passes (1.0 is the integer 1 to JSON Schema, which the schema checks too).
            numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (got, want))
            if got != want or (type(got) is not type(want) and not numeric):
                why = f"{name} must be {want!r}"
                break
    limit = guard.get("max_text_chars")
    if why is None and isinstance(limit, dict):
        size = 0
        for name in limit.get("params") or []:
            value = args.get(name)
            if value is None:
                continue
            if not isinstance(value, str):
                why = f"{name} must be text"
                break
            size += len(value)
        if why is None and size > int(limit["max"]):
            why = f"the text is {size} characters, above {int(limit['max'])}"
    limit = guard.get("max_items")
    if why is None and isinstance(limit, dict):
        count = sum(_urls(args.get(name)) for name in limit.get("params") or [])
        if count > int(limit["max"]):
            why = f"{count} reference images and masks, above {int(limit['max'])}"
    if why is None:
        return None
    log.info("guard refused model=%s reason=%s", meta.get("model_id"), why)
    return {"error": f"request refused before it reached the provider: {why}", "model_id": meta.get("model_id"),
            "code": "guard_refused", "reason": why}


class GuardRefused(web.HTTPClientError):
    status_code = 422


def guarded_cost(guard: dict, result: Any) -> float | None:
    """fal's cost of one job: its reported cost, else usage tokens x the guard's rates. None when neither is given.
    Output tokens not reported as text are priced at the image rate (the dearest): an upper bound."""
    if not isinstance(result, dict):
        return None
    for key in ("cost_usd", "cost"):
        value = result.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    usage = result.get("usage")
    rates = (guard.get("cost_alert") or {}).get("usd_per_million_tokens") or {}
    if not isinstance(usage, dict) or not rates:
        return None

    def n(*keys):
        return sum(usage[k] for k in keys if isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool))

    inputs = n("input_tokens", "prompt_tokens")
    output = n("output_tokens", "completion_tokens")
    text = n("output_text_tokens", "text_tokens") + n("reasoning_tokens", "thinking_tokens", "thoughts_tokens")
    image = n("output_image_tokens", "image_tokens")
    if not (inputs or output or text or image):
        return None
    if not image:
        image = max(0, output - n("output_text_tokens", "text_tokens"))
    cost = (inputs * float(rates.get("input", 0)) + text * float(rates.get("output_text", 0))
            + image * float(rates.get("output_image", 0))) / 1e6
    return cost if math.isfinite(cost) else None


def _images(result: Any) -> int | None:
    if not isinstance(result, dict):
        return None
    images = result.get("images")
    if isinstance(images, list):
        return len(images)
    return 1 if result.get("image") else None


def log_guarded_job(meta: dict, model_id: str, request_id: Any, result: Any) -> None:
    """The per-job check of a guarded cap: one `fal_job_cost` line (cost beside the app price), an alert above
    cost_alert.ratio x price, and an alert when one_output gets other than one image. Never fails a job."""
    guard = _guard(meta)
    if not guard:
        return
    try:
        price = float(meta.get("price") or 0.0)
        if guard.get("one_output"):
            count = _images(result)
            if count != 1:
                log.error("%s", json.dumps({"event": "fal_guard_output_count", "model_id": model_id,
                                            "fal_request_id": request_id, "images": count}))
        alert = guard.get("cost_alert")
        if not isinstance(alert, dict):
            return
        cost = guarded_cost(guard, result)
        line = {"event": "fal_job_cost", "model_id": model_id, "fal_request_id": request_id, "price": price,
                "cost": cost, "tier": (app_tier(meta) or (None, None))[1]}
        if cost is None:
            log.warning("%s", json.dumps({**line, "event": "fal_job_cost_unknown"}))
        elif cost > float(alert.get("ratio", 0.8)) * price:
            log.error("%s", json.dumps({**line, "event": "fal_cost_alert", "ratio": round(cost / price, 4) if price else None}))
        else:
            log.info("%s", json.dumps(line))
    except Exception:  # noqa: BLE001 - a log line never fails a job
        log.exception("guarded job line for %s could not be written", model_id)


def build_input(payload: dict[str, Any], meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize a storyboard payload into fal `arguments` (pure, unit-testable).

    `meta` is the model's catalog entry. Two optional keys let a model declare an
    input shape that differs from the i2v default:

      source_key      the argument name carrying the source asset (default image_url)
      source_is_list  wrap it in a list (default false)
      extra_args      fixed arguments merged in LAST, overriding the payload
      default_args    fallback arguments merged in FIRST; the payload overrides them

    Both default to today's behaviour, so the 170 existing models are unaffected.
    They exist because a model that wants a different name rejects the request
    outright -- openai/gpt-image-2/edit returns
    `{'loc': ['body','image_urls'], 'msg': 'Field required'}` for image_url --
    and that is a 502 at call time, not something registration can catch.
    """
    meta = meta or {}
    # Required-but-defaultable inputs. Applied FIRST so the caller's payload wins:
    # fal-ai/minimax-music/v2 rejects any request without `lyrics_prompt`
    # ({'loc': ['body','lyrics_prompt'], 'msg': 'Field required'}), but a caller
    # asking for sung lyrics must still be able to supply their own. Contrast
    # extra_args below, which are identity and deliberately override.
    args = dict(meta.get("default_args") or {})
    args.update({k: v for k, v in payload.items() if k not in ("model_id", "source_url")})
    src = payload.get("source_url")
    if src:
        key = meta.get("source_key") or SOURCE_KEY
        args[key] = [src] if meta.get("source_is_list") else src
    # Fixed arguments that are part of the capability's IDENTITY, not tunables.
    # gemini-text is fal-ai/any-llm pinned to google/gemini-2.5-flash; letting a
    # caller's payload override `model` there would silently bill a different
    # model than the one the capability advertises, so these are applied last
    # and deliberately win.
    args.update(meta.get("extra_args") or {})
    if meta.get("sized") and isinstance(meta.get("size"), dict):
        # LPA-819: fal's default for every priced parameter the request leaves out, sent explicitly, so fal renders
        # exactly what was priced (each injected value is fal's schema default; a CI test checks it).
        args = size_variants.inject_defaults(meta["size"], args)
    return args


def fal_input(payload: dict[str, Any], meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """The arguments a job sends: build_input (kept byte for byte as the fleet's), then the guard's `app_tier`: the
    app's own tier, never the caller's (LPA-855). The size check prices the caller's tier, so a dearer one is refused
    on a variant before this ever applies."""
    args = build_input(payload, meta)
    tier = app_tier(meta)
    if tier is not None and tier[1] is not None:
        args[tier[0]] = tier[1]
    return args


def extract_text(result: Any) -> str | None:
    """Text-output caps (ASR, multimodal reasoning) return prose, never an asset URL."""
    if not isinstance(result, dict):
        return None
    for key in ("text", "output", "transcription"):
        v = result.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return None


def extract_chunks(result: Any) -> list[Any] | None:
    """Timed segments from an ASR result.

    fal's whisper returns `chunks: [{"timestamp": [start, end], "text": ...}]`
    alongside the flat transcript, and `chunk_level` defaults to "segment", so
    they arrive whether or not a caller asks. The text path below used to build
    a fresh dict holding only `text` and `model_id`, which dropped them.

    Nothing downstream can recover a timing that was never forwarded, and
    without timings a transcript cannot drive filler removal, pause
    tightening, synced captions or clip boundaries. Measured 2026-10-02 from
    the agent side: a 14s speech clip transcribed correctly through both
    `wizper` and `whisper-word` and came back with zero cues, an empty SRT and
    no warning — three separate verbs then reported three different wrong
    causes, none of them this one.
    """
    if not isinstance(result, dict):
        return None
    v = result.get("chunks")
    if isinstance(v, list) and v:
        return v
    return None


_ASSET_KEYS = ("images", "video", "audio", "image", "model_mesh", "model_meshes", "model_glb", "preview_video")


def extract_url(result: Any) -> str | None:
    """Pull the primary asset URL out of a fal result across image/video/audio/3D shapes."""
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("url"), str):
        return result["url"]
    # `model_mesh` / `model_meshes` carry the 3D caps' asset (tripo, rodin, triposplat).
    # Those renders SUCCEED — they just never populate `url`, so omitting these keys
    # reported a completed, billed render as a failure.
    # `preview_video` is the HDR caps' viewable output (the EXR frames ship separately).
    # `model_glb` is meshy v7's asset (image-to-3d and multi-image-to-3d). Without it a
    # finished, billed meshy render came back as "no asset url" (LPA-516: 4 in 36 h on prod).
    for key in _ASSET_KEYS:
        v = result.get(key)
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("url"):
            return v[0]["url"]
        if isinstance(v, dict) and isinstance(v.get("url"), str):
            return v["url"]
    return _any_file_url(result)


# Keys that hold a by-product, never the asset itself: only used when nothing else is there.
_SECONDARY_FILE_KEYS = ("thumbnail", "preview", "poster", "mask", "debug")
_INPUT_KEYS = {"input", "inputs", "request", "params", "arguments"}


def _file_url(item: Any) -> str | None:
    if isinstance(item, dict) and isinstance(url := item.get("url"), str) and url.strip():
        return url
    return None


def _any_file_url(result: dict) -> str | None:
    """Last resort before reporting a paid result as failed: any fal File object in the result.

    fal adds output keys per endpoint (meshy's `model_glb` was one). A new key used to turn a
    finished, billed render into a 502 "no asset url", with the asset sitting in `raw`. A top-level
    `{url, content_type}` (or a list of them) is a fal File, so it is the product; by-products
    (thumbnails, previews) are taken only when nothing else is there.
    """
    secondary: str | None = None
    for key, v in result.items():
        item = v[0] if isinstance(v, list) and v else v
        if not (url := _file_url(item)) or "content_type" not in item:
            continue
        if not any(s in key.lower() for s in _SECONDARY_FILE_KEYS):
            return url
        secondary = secondary or url
    return secondary


def extract_draft_cache_url(result: Any) -> str | None:
    """Draft-tier FLUX.3 returns a cache handle alongside the asset.

    It is the ONLY handle `flux-3-draft-enhance` can use to promote that exact
    take to full quality, so dropping it here makes the draft unpromotable and
    the caller has to re-render (and re-pay) to get another one.
    """
    if not isinstance(result, dict):
        return None
    v = result.get("draft_cache")
    if isinstance(v, dict) and isinstance(v.get("url"), str) and v["url"].strip():
        return v["url"]
    v2 = result.get("draft_cache_url")
    if isinstance(v2, str) and v2.strip():
        return v2
    return None


def extract_usage(result: Any) -> dict[str, Any] | None:
    """What the provider says it actually billed, for per-token capabilities.

    Capabilities priced per 1000 tokens are billed on input PLUS generated
    tokens, and the generated count is not knowable before dispatch. So the
    caller's cost estimate has to assume the endpoint's `max_tokens` ceiling,
    which is an upper bound and nothing better: on a one-word answer it
    over-quotes by ~50x.

    fal reports the real numbers as `usage: {input_tokens, output_tokens}` and
    this runner was dropping them on the floor. Passing them through is what
    lets spend reconcile to what was actually billed instead of to a ceiling.

    Additive by construction: returns None unless the provider sent it, so every
    capability that does not report usage keeps its exact existing body.
    """
    if not isinstance(result, dict):
        return None
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    counts = {
        k: usage[k]
        for k in ("input_tokens", "output_tokens")
        if isinstance(usage.get(k), int)
    }
    return counts or None


# LoRA trainers return their product as a weights FILE, not a media asset:
# fal-ai/flux-lora-fast-training / flux-2 / qwen trainers -> `diffusers_lora_file`,
# the wan trainers -> `lora_file`. None of the media keys match, so until
# 2026-09-25 a training run that fal completed (and billed) came back as a 502
# "no asset url in fal result" with the weights sitting in `raw` — measured on
# flux-lora-training: 152s, 131 MB safetensors produced, job reported failed.
TRAINER_WEIGHT_KEYS = ("diffusers_lora_file", "lora_file")


def extract_trainer_weights(result: Any) -> str | None:
    """The weights URL of a LoRA-trainer result, or None."""
    if not isinstance(result, dict):
        return None
    for key in TRAINER_WEIGHT_KEYS:
        v = result.get(key)
        if isinstance(v, dict) and isinstance(v.get("url"), str) and v["url"].strip():
            return v["url"]
        if isinstance(v, str) and v.strip():
            return v
    return None


def extract_seed(result: Any) -> int | None:
    """The seed the provider says it actually used, when it reports one.

    A caller that pins `seed` needs the provider's own echo to prove the pin
    was honoured: the value the caller sent proves only that it was sent. fal
    reports it as a top-level `seed` on every endpoint whose output schema
    declares one (e.g. bytedance seedance, bernini-r, wan-2.2), and this runner
    was dropping it, so every scene's reported seed read as absent.

    Additive by construction: returns None unless the provider sent an integer
    seed (bool is rejected - it is an int subclass in Python), so a capability
    that reports no seed keeps its exact existing body.
    """
    if not isinstance(result, dict):
        return None
    v = result.get("seed")
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def moderated_output_response(model_id: str, result: Any) -> dict[str, Any] | None:
    """Body for an output fal's safety checker blacked out (pure), or None when it did not.

    fal does not refuse a flagged render: it answers 200 with a black placeholder in `images`
    and `has_nsfw_concepts: [true]` (LPA-662: fal-ai/flux-pro/kontext, 7 black 1024x768 frames
    booked and billed as success). Every image flagged is a content-policy refusal of the
    output, worded as fal's own typed entry so the Agent's existing parser reads
    `generated_image` as "the finished render was refused". A flag list that does not line up
    with `images` is not evidence and changes nothing.
    """
    if not isinstance(result, dict):
        return None
    images, flags = result.get("images"), result.get("has_nsfw_concepts")
    if not (isinstance(images, list) and isinstance(flags, list) and images and len(flags) == len(images)):
        return None
    if not all(flag is True for flag in flags):
        return None
    entry = ("[{'loc': ['body', 'generated_image'], 'msg': 'The provider safety checker flagged every "
             "generated image (has_nsfw_concepts); it returned a black placeholder.', "
             "'type': 'content_policy_violation'}]")
    # The typed entry must hold the FIRST `content_policy_violation` in the text: the Agent's
    # parser (lib/sdk/content-policy.ts) reads the entry around that first match.
    return {
        "error": f"provider_rejected_input: {model_id} refused the output (safety checker): {entry}",
        "model_id": model_id,
        "retryable": False,
        "kind": "content_policy",
    }


def _without_flagged_images(result: Any) -> Any:
    """`result` with the images fal's safety checker flagged removed, when some (not all) were (pure)."""
    if not isinstance(result, dict):
        return result
    images, flags = result.get("images"), result.get("has_nsfw_concepts")
    if not (isinstance(images, list) and isinstance(flags, list) and len(flags) == len(images)):
        return result
    if not any(flag is True for flag in flags):
        return result
    blocked = {url for img, flag in zip(images, flags) if flag is True and (url := _file_url(img))}
    clean = {**result, "images": [img for img, flag in zip(images, flags) if flag is not True]}
    return {
        key: [item for item in value if _file_url(item) not in blocked] if isinstance(value, list) else value
        for key, value in clean.items()
        if (value if key == "url" and isinstance(value, str) else _file_url(value)) not in blocked
    }


def _batch_outputs(original: Any, accepted: Any, primary: str | None) -> list[dict[str, str]]:
    """Prefer known asset keys and retain the provider's order within each batch."""
    if not isinstance(original, dict):
        return []
    outputs = []
    seen = set()
    for key in dict.fromkeys((*_ASSET_KEYS, *original)):
        assets = original.get(key)
        if not isinstance(assets, list) or len(assets) < 2 or not (items := accepted[key]):
            continue
        known = key in _ASSET_KEYS
        if not known and (
            not primary or key.lower() in _INPUT_KEYS or any(part in key.lower() for part in _SECONDARY_FILE_KEYS)
        ):
            continue
        urls = [url for item in items if (url := _file_url(item)) and (known or "content_type" in item)]
        outputs.extend({"url": url} for url in urls if url not in seen)
        seen.update(urls)
    return outputs


def build_response(model_id: str, result: Any) -> dict[str, Any]:
    """Build the runner's JSON body for a fal result (pure, unit-testable)."""
    moderated = moderated_output_response(model_id, result)
    if moderated:
        return moderated
    original, result = result, _without_flagged_images(result)
    weights = extract_trainer_weights(result)
    if weights:
        # The weights are the asset. The whole provider payload rides along as
        # `raw` because a trainer's other outputs (config_file, preprocessed
        # debug output) are part of the product and have no other channel.
        return {"url": weights, "model_id": model_id, "raw": result}
    url = extract_url(result)
    outputs = _batch_outputs(original, result, url)
    if not url and outputs:
        url = outputs[0]["url"]
    if url:
        out: dict[str, Any] = {"url": url, "model_id": model_id}
        if outputs:
            out["outputs"] = outputs
        # Additive: only draft-tier caps carry this, so non-draft responses keep
        # their exact existing shape rather than growing a null field.
        draft_cache_url = extract_draft_cache_url(result)
        if draft_cache_url:
            out["draft_cache_url"] = draft_cache_url
        usage = extract_usage(result)
        if usage:
            out["usage"] = usage
        seed = extract_seed(result)
        if seed is not None:
            out["seed"] = seed
        return out
    text = extract_text(result)
    if text:
        out_text: dict[str, Any] = {"text": text, "model_id": model_id}
        chunks = extract_chunks(result)
        if chunks:
            out_text["chunks"] = chunks
        usage = extract_usage(result)
        if usage:
            out_text["usage"] = usage
        return out_text
    return {"error": "no asset url in fal result", "model_id": model_id, "raw": result}


def response_status(response: dict[str, Any]) -> int:
    """HTTP status for a built response (pure, unit-testable).

    A result with neither an asset nor text must NOT come back as 200: the
    caller would book the run as a success, be billed for it, and only discover
    the failure when someone opens the missing asset. A content-policy refusal
    of the output is the caller's content, not a gateway fault: 422, like
    fal's own refusal of the input (rejected_input_response).
    """
    if "error" not in response:
        return 200
    return 422 if response.get("kind") == "content_policy" else 502


def is_start_timeout(exc: BaseException) -> bool:
    """fal's own "did not start within the start timeout" refusal (pure).

    fal answers 504 with an X-Fal-Request-Timeout-Type header when a request
    hit the caller-set start timeout — cancelled before processing, not billed.
    Any other 504 (an ingress blip) is not this and must not be relabelled.
    """
    if getattr(exc, "status_code", None) != 504:
        return False
    headers = getattr(exc, "response_headers", None) or {}
    return any(k.lower() == "x-fal-request-timeout-type" for k in headers)


def is_cancel_too_late(exc: BaseException) -> bool:
    """fal's answer to cancelling a request that already finished (pure).

    The queue API documents 400 {"status": "ALREADY_COMPLETED"}, its only 400 on
    this endpoint. Nothing is left to cancel, so it is not a failure. Depending
    on its version, the SDK raises httpx.HTTPStatusError (status on `.response`)
    or an error with its own `status_code`.
    """
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    return status == 400


def ran_after_start_response(model_id: str, elapsed_s: float) -> dict[str, Any]:
    """Body for fal's start-timeout 504 on a request that ran: not retryable as free, and explicit about billing."""
    return {
        "error": (
            f"provider_failed_after_start: {model_id} ran at the provider and then ended with its start-timeout "
            f"answer after {elapsed_s:.0f}s (the provider re-queued it); no result came back and the provider "
            "may have been billed"
        ),
        "model_id": model_id,
        "retryable": False,
    }


def rejected_input_response(model_id: str, exc: BaseException) -> dict[str, Any] | None:
    """Body for fal refusing the caller's input (pure), or None for any other failure.

    fal answers 422 for input validation, its content-policy refusals included:
    seedance-2.5 i2v refused a people-free sunset with `content_policy_violation`
    (2026-11-16, 0 billable units). That is the caller's input, not a gateway
    fault, and the same input fails the same way, so it is not retryable. Any other
    status (401/403 are our key, 429 our rate limit) stays a 502.
    """
    if getattr(exc, "status_code", None) != 422:
        return None
    detail = str(exc)
    # `kind` splits the two refusals a caller must handle oppositely (LPA-516): a content-policy
    # refusal is one provider's moderation, so another provider may take the same input; a
    # validation refusal (bad enum, invalid voice id, a missing side) fails on every provider the
    # same way, so the caller must change the input, not move it.
    kind = "content_policy" if "content_policy_violation" in detail else "validation"
    reason = " (content_policy_violation)" if kind == "content_policy" else " (validation)"
    body: dict[str, Any] = {
        "error": f"provider_rejected_input: {model_id} refused the input{reason}: {detail}",
        "model_id": model_id,
        "retryable": False,
        "kind": kind,
    }
    headers = getattr(exc, "response_headers", None) or {}
    billable = next((v for k, v in headers.items() if k.lower() == "x-fal-billable-units"), None)
    if billable is not None:
        body["provider_billable_units"] = billable
    return body


def billed_units(result: Any = None, exc: BaseException | None = None) -> dict[str, Any]:
    """What fal reports it billed for one job (pure): `usage` token counts from a result, and the
    x-fal-billable-units header from a failed call. Empty when fal reported neither.

    A successful call's response headers are not exposed by fal_client's queue handle, so on success only `usage`
    can be read; fal's billing export remains the record for per-second and per-image models (LPA-819 W4)."""
    out: dict[str, Any] = {}
    usage = extract_usage(result) if result is not None else None
    if usage:
        out["usage"] = usage
    if exc is not None:
        headers = getattr(exc, "response_headers", None) or {}
        units = next((v for k, v in headers.items() if k.lower() == "x-fal-billable-units"), None)
        if units is not None:
            out["billable_units"] = units
    return out


def log_billed(model_id: str, job: Any, result: Any = None, exc: BaseException | None = None) -> None:
    """One `fal billed` line per job, so fal's bill can be set against the price the host was paid (LPA-819)."""
    try:
        units = billed_units(result, exc)
        log.info("fal billed model=%s request_id=%s session=%s outcome=%s billed=%s", model_id,
                 getattr(getattr(job, "handle", None), "request_id", None), getattr(job, "session_id", None),
                 "ok" if exc is None else "error", json.dumps(units, sort_keys=True) if units else "unreported")
    except Exception:  # noqa: BLE001 - a log line never fails a job
        log.exception("fal billed line for %s could not be written", model_id)


def start_timeout_response(model_id: str, start_timeout: float | None = None) -> dict[str, Any]:
    """Body for a provider-queue timeout: retryable, and explicit that nothing ran."""
    waited = START_TIMEOUT_S if start_timeout is None else start_timeout
    return {
        "error": (
            f"provider_queue_timeout: {model_id} did not start at the provider within "
            f"{waited:.0f}s (provider queue full) — cancelled before processing, not billed by the provider"
        ),
        "model_id": model_id,
        "retryable": True,
    }


# The lease belongs to the SDK operation, including time before /generate.
LEASE_S: float = _env_seconds("LR_FAL_LEASE_S", 60.0, 0.0)
CLEANUP_TIMEOUT_S = 5.0
SSE_HEARTBEAT_S = 10.0


class ModelSlots:
    """Each model's capacity across ALL its apps (LPA-819 d2): node counts capacity per app, so a model with a base
    app, rungs and the shared apps could otherwise run (apps x capacity) jobs at once. A job holds one slot of its
    model from admission (validate) until it ends. A model with no limit here is not limited by the runner."""

    def __init__(self, limits: dict | None = None):
        self.limits = {k: int(v) for k, v in (limits or {}).items()}
        self.busy: dict[str, int] = {}

    def acquire(self, key: str | None) -> bool:
        limit = self.limits.get(key)
        if limit is None:
            return True
        if self.busy.get(key, 0) >= limit:
            return False
        self.busy[key] = self.busy.get(key, 0) + 1
        return True

    def release(self, key: str | None) -> None:
        if key in self.limits and self.busy.get(key, 0) > 0:
            self.busy[key] -= 1

    def free(self, key: str | None) -> int | None:
        """The model's free slots on this host; None: not limited here."""
        limit = self.limits.get(key)
        return None if limit is None else max(0, limit - self.busy.get(key, 0))


def live_admission(slots: ModelSlots, models: dict, static: dict, sessions: dict):
    """The heartbeat fields that make node admit a reservation only while the app's model has a free slot here, so
    an over-limit reservation is refused by node, unpaid, instead of paid and then refused by ModelSlots with 503
    model_at_capacity (prod 2026-12-19: 5 Seedance sessions on one host at capacity 4).

    `models`: app id -> the model keys its jobs count against (a shared app: all of its models); `static`: app id ->
    its catalog capacity; `sessions`: app id -> node's sessions on the app (MultiAppRunner.sessions).

    A model with free slots: status "ready", capacity = the app's sessions + the free slots (node admits at most that
    many more on it), within 1..its catalog capacity. No free slot: status "busy", which node does not admit
    (registry.go usable) while the app, its sessions and its registration stay. Never capacity 0 (node reads it as 1)
    and never an app left out (node drains it). An app with a model not limited here keeps its static entry."""
    def live(app_id: str) -> dict:
        keys = models.get(app_id)
        if keys is None:
            return {}
        frees = [slots.free(k) for k in keys]
        if any(f is None for f in frees):
            return {}
        free = max(frees, default=0)
        cap = max(1, min(int(static.get(app_id) or 0), sessions.get(app_id, 0) + free))
        return {"status": "ready" if free > 0 else "busy", "capacity": cap}
    return live


class ModelAtCapacity(web.HTTPServiceUnavailable):
    pass


class FalJob:
    def __init__(self, session_id, meta, slots: ModelSlots | None = None, model_key: str | None = None):
        self.session_id = session_id
        self.registration = meta  # the app this session reserved (a shared app's entry stays here)
        self.meta = meta  # the entry the job runs as (on a shared app: its model's, set at admission)
        self.slots = slots
        self.model_key = model_key  # the model whose capacity this job counts against (None: a shared app, not yet)
        self.slot = None  # the model key whose slot this job holds
        self.admitted = False
        self.submission = None
        self.handle = None
        self.provider_finished = False

    def admit(self, meta: dict, model_key: str | None) -> bool:
        """Take one slot of the job's model (once per session) and fix the entry it runs as. False: the model is at
        capacity on this host."""
        if self.admitted:
            return True
        if self.slots is not None and not self.slots.acquire(model_key):
            return False
        self.slot = model_key if self.slots is not None else None
        self.meta, self.model_key, self.admitted = meta, model_key, True
        return True

    def release_slot(self) -> None:
        if self.slot is not None and self.slots is not None:
            self.slots.release(self.slot)
        self.slot = None

    def _ended_at_provider(self) -> bool:
        return self.provider_finished or (self.submission is None and self.handle is None)

    async def cancel(self):
        """Cancel the provider request. The job's model slot is held until that cancel resolves (fal confirms it, the
        request had already finished, or the cancel gives up after CLEANUP_TIMEOUT_S), so the host never runs more
        of a model at fal than its capacity while a cancel is in flight."""
        if self._ended_at_provider():
            self.release_slot()
            return None
        if self.submission is not None and not self.submission.done():
            pending = asyncio.create_task(self._cancel_provider())
            # Also cancel submission if the cleanup never starts awaiting it.
            pending.add_done_callback(lambda _: self.submission.cancel())
            pending.add_done_callback(lambda _: self.release_slot())
            return pending
        try:
            await self._cancel_provider()
        finally:
            self.release_slot()

    async def _cancel_provider(self):
        if self.handle is None:
            try:
                self.handle = await self.submission
            except Exception:
                return  # The request failure is reported by run().
        try:
            await asyncio.wait_for(self.handle.cancel(), CLEANUP_TIMEOUT_S)
        except Exception as exc:
            if is_cancel_too_late(exc):
                log.info("Fal request for session %s finished before the cancel", self.session_id)
                return
            log.warning("Fal cancellation failed for session %s", self.session_id, exc_info=True)

    async def _poll_after_timeout(self, model_id, deadline):
        """A guarded cap's result after the client deadline: the SAME fal request, polled for up to
        FAL_POLL_AFTER_TIMEOUT_S more (a resubmit would bill twice). None when not guarded, not a timeout, or still
        not done."""
        if not _guard(self.meta).get("poll_after_timeout") or self.handle is None or not deadline.expired():
            return None
        request_id = getattr(self.handle, "request_id", None)
        log.warning("Fal request %s for session %s passed the client deadline; polling the same request", request_id,
                    self.session_id)
        try:
            return await asyncio.wait_for(self.handle.get(interval=QUEUE_POLL_INTERVAL_S), FAL_POLL_AFTER_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - the original timeout is reported
            log.warning("Fal request %s for session %s did not finish while polled after the deadline", request_id,
                        self.session_id, exc_info=True)
            return None

    async def run(self, payload, report_progress):
        try:
            return await self._run(payload, report_progress)
        finally:
            # A request that may still be running at fal keeps its slot until cancel() resolves (Sessions cancels
            # every job that did not succeed).
            if self._ended_at_provider():
                self.release_slot()

    async def _run(self, payload, report_progress):
        model_id = payload["model_id"]
        start_timeout = start_timeout_for(model_id, self.meta)
        submitted_at = asyncio.get_running_loop().time()
        provider_started = False
        deadline = asyncio.timeout(CLIENT_TIMEOUT_S)
        failure = None
        try:
            self.submission = asyncio.create_task(fal_client.submit_async(
                model_id, arguments=fal_input(payload, self.meta), start_timeout=start_timeout,
                headers=dict(OBJECT_LIFECYCLE_HEADERS),
            ))
            async with deadline:
                # Keep the HTTP request alive so cancellation can collect a late handle.
                handle = self.handle = await asyncio.shield(self.submission)
                last_status = None
                async for update in handle.iter_events(with_logs=True, interval=QUEUE_POLL_INTERVAL_S):
                    status_name = type(update).__name__
                    if status_name == "InProgress":
                        provider_started = True
                    if status_name != last_status:
                        # One line per change, so a long provider wait shows its states (LPA-506).
                        log.info("Fal request %s for session %s is %s after %.0fs",
                                 getattr(handle, "request_id", None), self.session_id, status_name,
                                 asyncio.get_running_loop().time() - submitted_at)
                        last_status = status_name
                    # Only progress metadata, never the provider result or binary.
                    progress = {"status": status_name}
                    if hasattr(update, "position"):
                        progress["position"] = update.position
                    logs = getattr(update, "logs", None)
                    if logs:
                        progress["logs"] = [
                            {k: entry[k] for k in ("message", "timestamp", "level")
                             if isinstance(entry.get(k), (str, int, float))}
                            for entry in logs if isinstance(entry, dict)
                        ]
                    report_progress(progress)
                result = await handle.get(interval=QUEUE_POLL_INTERVAL_S)
                self.provider_finished = True
                log_billed(model_id, self, result=result)
                log_guarded_job(self.meta, model_id, getattr(handle, "request_id", None), result)
                if isinstance(result, bytes):
                    return Result(200, result, "application/octet-stream")
                result = build_response(model_id, result)
                status = response_status(result)
        except Exception as exc:
            failure = exc
            late_result = await self._poll_after_timeout(model_id, deadline)
            if late_result is not None:
                self.provider_finished = True
                log_billed(model_id, self, result=late_result)
                log_guarded_job(self.meta, model_id, getattr(self.handle, "request_id", None), late_result)
                if isinstance(late_result, bytes):
                    return Result(200, late_result, "application/octet-stream")
                result = build_response(model_id, late_result)
                return Result(response_status(result), result)
            if deadline.expired():
                request_id = getattr(self.handle, "request_id", None)
                label = f"Request {request_id}" if request_id else "Request"
                error = f"{label} timed out after {CLIENT_TIMEOUT_S} seconds"
            else:
                error = str(exc)
            log_billed(model_id, self, exc=exc)
            elapsed = asyncio.get_running_loop().time() - submitted_at
            late = start_timeout is not None and elapsed > start_timeout + START_TIMEOUT_GRACE_S
            start_expired = is_start_timeout(exc)
            if start_expired and (provider_started or late):
                status = 502
                result = ran_after_start_response(model_id, elapsed)
            elif (rejected := rejected_input_response(model_id, exc)) is not None:
                status = 422
                result = rejected
            else:
                status = 503 if start_expired else 502
                result = (start_timeout_response(model_id, start_timeout) if start_expired
                              else {"error": error, "model_id": model_id})
        if status != 200:
            response = getattr(failure, "response", None)
            request_id = getattr(self.handle, "request_id", None) or getattr(failure, "request_id", None)
            if not request_id:
                headers = getattr(failure, "response_headers", None) or getattr(response, "headers", None) or {}
                request_id = next((value for name, value in headers.items() if name.lower() == "x-fal-request-id"), None)
            category = type(failure).__name__ if failure is not None else "invalid_provider_result"
            log.warning("%s", json.dumps({
                "event": "fal_job_failed", "model_id": model_id, "session_id": self.session_id,
                "fal_request_id": request_id, "error_category": result.get("kind", category),
                "upstream_status": getattr(failure, "status_code", None) or getattr(response, "status_code", None),
            }))
        return Result(status, result)


def model_key(name: str | None, meta: dict) -> str | None:
    """The model whose capacity a job on this catalog entry counts against: a variant's base model, else the entry
    itself; None for a shared app (its job's model is known only from the payload)."""
    if not isinstance(meta, dict) or meta.get("shared_tier"):
        return None
    return meta.get("variant_of") or name


def model_capacities(catalog: dict) -> dict[str, int]:
    """{model: capacity} of every base entry that states one (the limit ModelSlots holds across the model's apps)."""
    return {name: int(meta["capacity"]) for name, meta in (catalog or {}).items()
            if isinstance(meta, dict) and model_key(name, meta) == name and type(meta.get("capacity")) is int
            and meta["capacity"] > 0}


def fal_sessions(catalog, lease_s=None, capacities: dict | None = None, **options):
    """The sessions of every app of `catalog`. Each model's capacity (`capacities`, default model_capacities) holds
    across all of its apps, the shared apps included (ModelSlots)."""
    models = {app_id_for(name, meta): (meta, model_key(name, meta)) for name, meta in catalog.items()} if catalog \
        else {APP_ID: ({}, None)}
    slots = ModelSlots(model_capacities(catalog) if capacities is None else capacities)
    sessions = Sessions(
        LEASE_S if lease_s is None else lease_s, lambda sid, name: FalJob(sid, models[name][0], slots, models[name][1]),
        initial_state="submitting",
        logger=log,
        shutdown_timeout_s=5.0, **options,
    )
    sessions.slots = slots  # create_app advertises each app's admission from these (live_admission)
    return sessions


PRICE_GUARD_MODES = ("log", "refuse")


def price_guard_mode(raw: str | None = None) -> str:
    """FAL_PRICE_GUARD (LPA-819 plan v5, design item 6): `log` (the default: today's behaviour, a job its app's price
    does not cover runs and is logged) or `refuse` (every registration refuses it before fal is called). Any other
    value is warned about and read as `log`, the behaviour of every image before this flag."""
    value = (os.getenv("FAL_PRICE_GUARD", "") if raw is None else raw).strip().lower()
    if value in ("", "log"):
        return "log"
    if value == "refuse":
        return "refuse"
    if value not in _WARNED_GUARD_VALUES:
        _WARNED_GUARD_VALUES.add(value)
        log.warning("FAL_PRICE_GUARD=%r is not one of %s; using log", value, "|".join(PRICE_GUARD_MODES))
    return "log"


_WARNED_GUARD_VALUES: set[str] = set()


# --- input lengths for the price guard (LPA-819 S37) ---------------------------------------------------------------
# A model priced by an input file's length (lip sync, HappyWan edit, background removal...) cannot be priced from the
# request alone. sdk-service reads each input's length from the file header (media_probe) and routes the job to the
# cheapest app whose price covers it; the guard reads the same header here, with the same reader (media_probe.py and
# net_guard.py are byte-identical copies of sdk-service's), so it admits the job on that app. Probes run on their own
# small pool, off the event loop, under one wall-clock budget per job; an input not measured in time is unknown, and
# the guard bounds it at the longest input allowed (the top app), as before.
#
# The budget is a hard deadline on the probe thread itself, not only on the wait for it (LPA-819 S37 review). urllib's
# timeout bounds each socket operation, so a server dripping its headers a byte at a time, a chain of redirects or a
# slow DNS answer could otherwise hold a probe thread for minutes after the job gave up waiting, and with every thread
# held each other job's probe would time out and fall back to the old rule. So the guard does its own fetch (the same
# request media_probe.fetch_range makes, through net_guard's checks): a timer shuts every socket of the probe at the
# deadline, no connection, redirect hop or read starts after it, and each DNS lookup runs on a helper thread the probe
# stops waiting for at the deadline. Probes never queue: with no probe thread free the job is not measured (unknown).
GUARD_PROBE_BUDGET_S = 5.0
GUARD_PROBE_THREADS = 4
GUARD_PROBE_DNS_THREADS = 8  # DNS lookups past their deadline still running (getaddrinfo cannot be interrupted)
GUARD_PROBE_GRACE_S = 0.25  # the wait for a probe outlasts its deadline by this much, so a clean stop is collected
_GUARD_PROBE_POOL = None
_GUARD_PROBE_SLOTS = threading.BoundedSemaphore(GUARD_PROBE_THREADS)
_GUARD_DNS_SLOTS = threading.BoundedSemaphore(GUARD_PROBE_DNS_THREADS)


def guard_probe_budget(raw: str | None = None) -> float:
    """FAL_PRICE_GUARD_PROBE_S: seconds the guard may spend reading a job's input headers (default 5, sdk-service's
    budget; 0 turns measuring off: an input-length job then runs only on its top app)."""
    value = os.getenv("FAL_PRICE_GUARD_PROBE_S", "") if raw is None else raw
    try:
        budget = float(value) if str(value).strip() else GUARD_PROBE_BUDGET_S
    except ValueError:
        return GUARD_PROBE_BUDGET_S
    return min(max(budget, 0.0), 30.0) if math.isfinite(budget) else GUARD_PROBE_BUDGET_S


def _guard_probe_pool():
    global _GUARD_PROBE_POOL
    if _GUARD_PROBE_POOL is None:
        from concurrent.futures import ThreadPoolExecutor

        _GUARD_PROBE_POOL = ThreadPoolExecutor(max_workers=GUARD_PROBE_THREADS, thread_name_prefix="guard-probe")
    return _GUARD_PROBE_POOL


class ProbeDeadline:
    """One job's probe deadline (time.monotonic() `stop_at`), enforced on the probe thread: at the deadline a timer
    shuts down every socket the probe opened (a blocked read or handshake returns at once), and nothing new starts
    after it. Use as a context manager: leaving it cancels the timer and closes what is left."""

    def __init__(self, stop_at: float):
        self.stop_at = stop_at
        self.expired = False
        self._lock = threading.Lock()
        self._socks: set = set()
        self._timer = threading.Timer(max(0.0, stop_at - time.monotonic()), self.expire)
        self._timer.daemon = True

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        self._close_all()
        return False

    def left(self) -> float:
        """Seconds to the deadline; TimeoutError once it has passed."""
        rest = self.stop_at - time.monotonic()
        if self.expired or rest <= 0:
            raise TimeoutError("guard probe budget spent")
        return rest

    def expire(self) -> None:
        with self._lock:
            self.expired = True
        self._close_all()

    def _close_all(self) -> None:
        with self._lock:
            socks, self._socks = list(self._socks), set()
        for sock in socks:
            _shut(sock)

    def track(self, sock) -> None:
        """Shut `sock` at the deadline. A duplicate of its descriptor is kept too: an https connection's TLS wrap
        detaches `sock` itself (its fileno becomes -1), and shutdown() on the duplicate still ends the connection, so a
        blocked TLS handshake or read returns at the deadline as a plain one does."""
        try:
            dup = sock.dup()
        except OSError:
            dup = None
        with self._lock:
            if not self.expired:
                self._socks.add(sock)
                if dup is not None:
                    self._socks.add(dup)
                return
        _shut(sock)
        if dup is not None:
            _shut(dup)
        raise TimeoutError("guard probe budget spent")

    def resolve(self, host, port, *args, **kwargs):
        """socket.getaddrinfo, waited for until the deadline only: the lookup runs on a helper thread (at most
        GUARD_PROBE_DNS_THREADS at once), so a slow resolver never holds the probe thread past it."""
        left = self.left()
        if not _GUARD_DNS_SLOTS.acquire(blocking=False):
            raise TimeoutError("too many guard probe DNS lookups in flight")
        box: dict = {}

        def lookup():
            try:
                box["infos"] = socket.getaddrinfo(host, port, *args, **kwargs)
            except BaseException as error:  # noqa: BLE001 - handed to the probe thread
                box["error"] = error
            finally:
                _GUARD_DNS_SLOTS.release()

        helper = threading.Thread(target=lookup, name="guard-dns", daemon=True)
        helper.start()
        helper.join(left)
        if helper.is_alive() or self.expired:
            raise TimeoutError(f"DNS lookup of {host!r} outlasted the guard probe budget")
        if "error" in box:
            raise box["error"]
        return box["infos"]


def _shut(sock) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _probe_connection(base, url: str, deadline: ProbeDeadline):
    """Connect using the public addresses checked for this URL, within the probe deadline."""

    class Connection(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = self._deadline_connection

        def _deadline_connection(self, address, timeout=None, source_address=None, **_):
            host, port = address
            infos = []

            def resolve(_host, _port):  # Use the connection's host spelling and port.
                infos.extend(deadline.resolve(host, port, 0, socket.SOCK_STREAM))
                return infos

            net_guard.check_public_http_url(url, resolve=resolve)
            if not infos:  # net_guard checks numeric literals without calling the resolver
                infos = deadline.resolve(host, port, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
                if any(not net_guard._is_public(info[4][0]) for info in infos):
                    raise net_guard.BlockedAddress(f"host {host!r} resolves to a non-public address")
            error: OSError = OSError(f"no address for {host!r}")
            for family, kind, proto, _canon, sockaddr in infos:
                sock = socket.socket(family, kind, proto)
                try:
                    deadline.track(sock)
                    sock.settimeout(min(timeout, deadline.left()) if timeout else deadline.left())
                    if source_address:
                        sock.bind(source_address)
                    sock.connect(sockaddr)
                    return sock
                except TimeoutError:
                    _shut(sock)
                    raise
                except OSError as exc:
                    _shut(sock)
                    error = exc
            raise error

    return Connection


_PROBE_SSL_CONTEXT = None  # tests only: a context trusting a local certificate; None = the default verifying one


def _probe_opener(deadline: ProbeDeadline):
    import http.client
    import urllib.request

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_probe_connection(http.client.HTTPConnection, req.full_url, deadline), req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_probe_connection(http.client.HTTPSConnection, req.full_url, deadline), req,
                                context=_PROBE_SSL_CONTEXT or self._context)

    opener = urllib.request.OpenerDirector()  # Install only HTTP(S) handlers and no proxies.
    for handler in (HTTP(), HTTPS(), urllib.request.HTTPRedirectHandler(), urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener


def probe_fetch_range(url: str, start: int, length: int, deadline: ProbeDeadline) -> tuple[bytes, int | None]:
    """media_probe.fetch_range's request and answer (bytes from `start`, the file's total size when the server says
    it), through net_guard's checks, held to `deadline` on this thread (ProbeDeadline)."""
    import urllib.request

    request = urllib.request.Request(url, headers={"Range": f"bytes={start}-{start + length - 1}"})
    r = _probe_opener(deadline).open(request, timeout=min(media_probe.TIMEOUT_S, deadline.left()))  # noqa: S310
    with r:
        status = getattr(r, "status", 200)
        total = None
        content_range = r.headers.get("Content-Range") or ""
        if "/" in content_range and content_range.rsplit("/", 1)[1].strip().isdigit():
            total = int(content_range.rsplit("/", 1)[1])
        elif status == 200 and (r.headers.get("Content-Length") or "").isdigit():
            total = int(r.headers["Content-Length"])
        if status == 200 and start > 0:
            raise ValueError("the server ignored the Range header")
        chunks, got = [], 0
        while got < length:
            deadline.left()
            chunk = r.read(min(media_probe.CHUNK_BYTES, length - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks), total


def _input_url(value: Any) -> str | None:
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    return value if isinstance(value, str) else None


def measure_inputs(args: dict, names: list, unit: str, stop_at: float | None = None) -> dict:
    """{input name: (url, length in `unit`)} for each input of `names` media_probe could read (probe_fetch_range:
    net_guard's public hosts only). Blocking: run it on the probe pool. `stop_at` (time.monotonic(); default
    media_probe.TIMEOUT_S from now) is a hard deadline for the whole call (ProbeDeadline). Mirrors sdk-service's
    _size_measure."""
    out: dict = {}
    with ProbeDeadline(time.monotonic() + media_probe.TIMEOUT_S if stop_at is None else stop_at) as deadline:
        for name in names:
            if deadline.expired or time.monotonic() >= deadline.stop_at:
                break
            url = _input_url(args.get(name))
            if url is None:
                continue
            length = media_probe.measure(url, unit, lambda u, start, n: probe_fetch_range(u, start, n, deadline))
            if length is not None:
                out[name] = (url, length)
    return out


def _measure_in_slot(*args) -> dict:
    try:
        return measure_inputs(*args)
    finally:
        _GUARD_PROBE_SLOTS.release()


async def guard_measure(meta: dict, payload: dict, budget_s: float | None = None) -> dict | None:
    """The input lengths the price guard prices `payload` by on `meta`'s app ({name: (url, length)}), or None when
    the job has no input to measure. Never raises: an input that cannot be read is left out (unknown). Never waits
    for a probe thread: with all GUARD_PROBE_THREADS busy it answers {} at once (unknown: the old rule)."""
    size = meta.get("size") if isinstance(meta, dict) else None
    if not isinstance(size, dict) or size.get("exception") or not isinstance(payload, dict):
        return None
    try:
        args = build_input(payload, meta)
        names = size_variants.needs_measuring(size, args)
    except Exception:  # noqa: BLE001 - the guard then bounds the job, as before
        log.exception("price guard of %s could not read its inputs", meta.get("model_id"))
        return None
    if not names:
        return None
    budget = guard_probe_budget() if budget_s is None else budget_s
    if budget <= 0:
        return {}
    if not _GUARD_PROBE_SLOTS.acquire(blocking=False):
        log.warning("price guard probe skipped model=%s inputs=%s: all %d probe threads busy", meta.get("model_id"),
                    ",".join(names), GUARD_PROBE_THREADS)
        return {}
    unit = (size.get("rule") or {}).get("input_unit", "seconds")
    loop = asyncio.get_running_loop()
    stop_at = time.monotonic() + budget
    try:
        work = _guard_probe_pool().submit(_measure_in_slot, args, names, unit, stop_at)
    except BaseException:
        _GUARD_PROBE_SLOTS.release()
        raise
    # A work item cancelled before a thread picked it up never runs _measure_in_slot: give its slot back here.
    work.add_done_callback(lambda done: done.cancelled() and _GUARD_PROBE_SLOTS.release())
    future = asyncio.wrap_future(work, loop=loop)
    try:
        return await asyncio.wait_for(future, timeout=budget + GUARD_PROBE_GRACE_S)
    except asyncio.TimeoutError:
        log.warning("price guard probe timeout model=%s inputs=%s budget=%.1fs", meta.get("model_id"),
                    ",".join(names), budget)
    except Exception:  # noqa: BLE001
        log.exception("price guard probe of %s failed", meta.get("model_id"))
    return {}


def _lengths_for(args: dict, measured: dict | None) -> dict:
    """{name: length} of the inputs in `measured` whose URL is the one `args` sends to fal (a length read from
    another file never sizes this job)."""
    out = {}
    for name, entry in (measured or {}).items():
        if isinstance(entry, tuple) and len(entry) == 2 and _input_url(args.get(name)) == entry[0]:
            out[name] = entry[1]
    return out


def price_guard_refusal(meta: dict, payload: dict, measured: dict | None = None, *,
                        refuse_unknown: bool = False) -> dict | None:
    """With FAL_PRICE_GUARD=refuse: None when this registration's price covers fal's cost of the request, else the
    413 body. It holds on every registration, the base app and each variant, on fleet and LCC hosts alike, so no
    host is paid less than fal charges for the job it runs (LPA-819 rule 2).

    The cost is size_variants.request_cost on the arguments fal will receive (build_input), with our size limits
    off: the guard asks only whether the price covers the job. Refused:
      size_above_price  the cost is above the price;
      size_unknown      the size cannot be read from the request, or it follows an input file's length that could not
                        be measured here and even the longest length allowed costs more than the price;
      size_unpriced     a tier value with no established rate.
    A model whose cost cannot be proven at all (a size `exception`, not offered) runs, logged, as today; so does a
    catalog entry with no size block.

    `measured` ({input name: (url, length)}, guard_measure) is the length of each input file as this host read it
    from the file's header, with media_probe, the reader sdk-service routes by (LPA-819 S37). A length counts only
    for the URL it was read from. With every input measured, the job is priced at its real size, so it runs on the
    cheapest app whose price covers it, the app sdk-service picked; never on a length the caller states.

    `refuse_unknown` (a shared app, shared_refusal): an input that could not be measured is refused (size_unknown)
    instead of admitted when the longest input allowed fits the price (owner D3, 2026-12-17)."""
    size = meta.get("size")
    if not isinstance(size, dict) or size.get("exception"):
        if isinstance(size, dict):
            log.info("price guard model=%s skipped: %s", meta.get("model_id"), size["exception"])
        return None
    price = float(meta.get("price") or 0.0)
    try:
        args = build_input(payload, meta)
        rule = size.get("rule") or {}
        if isinstance(rule.get("param"), str) and "fal_default" in rule and rule["param"] not in args:
            # This host sends no default (an LCC base app): fal renders its own default ("auto"), not the release's
            # concrete default, so that is what is priced (LPA-819 v5).
            args = {**args, rule["param"]: rule["fal_default"]}
        lengths = _lengths_for(args, measured)
        cost, quantity, reason = size_variants.request_cost(size, args, lengths or None, limits=False)
        if lengths and reason is None:
            log.info("price guard model=%s price=%g cost=%g quantity=%g input_measured fits=%s", meta.get("model_id"),
                     price, cost, quantity, size_variants.covers(price, cost))
        if reason == size_variants.UNKNOWN and size_variants.needs_measuring(size, args) and not refuse_unknown:
            bound = size_variants.bound_cost(size, args)  # the longest input allowed: covered whatever its length
            if bound is not None and size_variants.covers(price, bound):
                log.info("price guard model=%s price=%g bound=%g input_unmeasured fits=True", meta.get("model_id"),
                         price, bound)
                return None
    except Exception:  # noqa: BLE001 - a guard that cannot work out the cost never admits the job
        log.exception("price guard of %s could not work out the cost", meta.get("model_id"))
        cost, quantity, reason = None, None, size_variants.UNKNOWN
    if reason is None and size_variants.covers(price, cost):
        return None
    code = {None: "size_above_price", size_variants.UNPRICED: "size_unpriced"}.get(reason, "size_unknown")
    log.warning("price guard refused model=%s app_price=%g cost=%s quantity=%s code=%s", meta.get("model_id"), price,
                _fmt(cost), _fmt(quantity), code)
    error = ("request costs more at fal than this offering pays" if code == "size_above_price"
             else "the request's cost at fal cannot be worked out, so this offering cannot run it")
    return {"error": error, "code": code, "model_id": meta.get("model_id"), "price": price, "cost": cost,
            "quantity": quantity, **({"variant": meta["variant"]["name"]} if meta.get("variant") else {}),
            **({"app": meta["shared_tier"]["app_id"], "capability": meta.get("capability")}
               if meta.get("shared_tier") else {})}


def shared_refusal(meta: dict, payload: dict, measured: dict | None = None) -> dict | None:
    """The size check of a job on a shared app (`meta` from shared_job_meta), whatever FAL_PRICE_GUARD says: the
    model's own price guard at the shared app's price (price_guard_refusal), refusing a cost above the price, an
    unpriced tier, a size fal refuses and an unknown size, an unmeasured input included (no bound: owner D3). The
    rule's upper bound (the price at most max(1.25 x cost, cost + $0.02)) is sdk-service's to enforce at routing; a
    job paid above it here runs and is logged."""
    refusal = price_guard_refusal(meta, payload, measured, refuse_unknown=True)
    if refusal is not None:
        return refusal
    try:
        cost = size_variants.request_cost(meta["size"], build_input(payload, meta),
                                          _lengths_for(build_input(payload, meta), measured) or None, limits=False)[0]
        log.info("shared app=%s capability=%s price=%g cost=%s within_rule=%s", meta["shared_tier"]["app_id"],
                 meta.get("capability"), meta["price"], _fmt(cost),
                 cost is not None and size_variants.within_rule(meta["price"], cost))
    except Exception:  # noqa: BLE001 - a log line never fails a job
        log.exception("shared app log line for %s could not be written", meta.get("capability"))
    return None


def size_check(meta: dict, payload: dict, measured: dict | None = None) -> dict | None:
    """The size check of one job: with FAL_PRICE_GUARD=refuse, first the price guard (price_guard_refusal) on every
    registration; then the fleet's phase-2 check (size_refusal) when size_checked, else, on an LCC host, main's
    (managed_size_refusal for a variant, main's base log line for a base app). A job on a shared app gets
    shared_refusal alone, always. None, or the 413 body."""
    if meta.get("shared_tier"):
        return shared_refusal(meta, payload, measured)
    # Refuse mode refuses an unknown size on every app, an unmeasured input included (owner: refuse unmeasurable
    # inputs, review 2026-12-17): the bound at the longest input is never admitted here.
    if price_guard_mode() == "refuse" and (
            refusal := price_guard_refusal(meta, payload, measured, refuse_unknown=True)) is not None:
        return refusal
    if meta.get("managed_base_paused") and meta.get("variant"):
        # These managed variants require cost coverage even in phase-2 mode.
        return managed_size_refusal(meta, payload)
    if size_checked(meta):
        return size_refusal(meta, payload)
    if meta.get("managed_variant"):
        return managed_size_refusal(meta, payload)
    main_base_log(meta, payload)
    return None


def _shared_registration(backend) -> dict | None:
    """The shared app's entry a session reserved, or None for any other app."""
    registration = getattr(backend, "registration", None)
    return registration if isinstance(registration, dict) and registration.get("shared_tier") else None


def add_fal_routes(app, sessions, route=None):
    add_routes(app, sessions, route=route, sse_heartbeat=lambda: SSE_HEARTBEAT_S)

    def job_meta(backend, payload):
        """(the entry this payload runs as on the job's app, its model key): the app's own entry, or on a shared app
        the payload's model (shared_job_meta, which raises its refusal here)."""
        registration = _shared_registration(backend)
        if registration is None:
            return backend.meta, getattr(backend, "model_key", None)
        meta, refusal = shared_job_meta(registration, payload)
        if refusal is not None:
            raise GuardRefused(text=json.dumps(refusal), content_type="application/json")
        return meta, meta["capability"]

    def validate(backend, payload, measured):
        if not isinstance(payload, dict) or not isinstance(payload.get("model_id"), str) or not payload["model_id"].strip():
            raise web.HTTPBadRequest(text="model_id is required")
        meta, key = job_meta(backend, payload)
        if meta.get("model_id") and payload["model_id"] != meta["model_id"]:
            raise web.HTTPBadRequest(text="model_id does not match the reserved offering")
        if (refusal := guard_refusal(meta, payload)) is not None:
            raise GuardRefused(text=json.dumps(refusal), content_type="application/json")
        if (refusal := size_check(meta, payload, measured)) is not None:
            raise SizeAboveVariant(text=json.dumps(refusal), content_type="application/json")
        if hasattr(backend, "admit") and not backend.admit(meta, key):
            log.warning("model at capacity model=%s app=%s", key, app_id_for(key, getattr(backend, "registration", {})))
            raise ModelAtCapacity(text=json.dumps({
                "error": "this host runs as many jobs of this model as it can; try again or another host",
                "code": "model_at_capacity", "capability": key}), content_type="application/json")

    async def measure(job, payload):
        """Read input lengths after reservation. Retries reuse the admitted payload's lengths."""
        registration = _shared_registration(job.backend)
        if registration is None and price_guard_mode() != "refuse":
            return None, None
        key = json.dumps(payload, sort_keys=True)
        admitted = getattr(job, "guard_measured", None)
        if admitted is not None and job.payload_key == key and admitted[0] == key:
            return key, admitted[1]
        meta = job.backend.meta
        if registration is not None:  # a shared app measures as the payload's model (shared_refusal)
            meta, refusal = shared_job_meta(registration, payload)
            if refusal is not None:
                return key, None
        return key, await guard_measure(meta, payload)

    def prepare(backend, payload):
        """The payload the job runs: on a shared app, without SHARED_FIELD, which names the model for this runner and
        is not a fal argument (no cost function reads it, so the checks above priced the same job)."""
        if _shared_registration(backend) is not None and isinstance(payload, dict):
            return {k: v for k, v in payload.items() if k != SHARED_FIELD}
        return payload

    async def generate(request):
        job = key = measured = None

        async def before_submit(reserved, payload):
            nonlocal job, key, measured
            job = reserved
            key, measured = await measure(job, payload)

        response = await submit_request(
            request, sessions, route=route, before_submit=before_submit, prepare=prepare,
            validate=lambda backend, payload: validate(backend, payload, measured),
            conflict="session already has different generation parameters",
        )
        if key is not None and job.payload_key == key and getattr(job, "guard_measured", None) is None:
            job.guard_measured = (key, measured)  # the lengths this payload was admitted with
        return response

    app.router.add_post((route.path if route else "") + "/generate", generate)


async def _handle_health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generic fal proxy Live Runner app.")
    p.add_argument("--orchestrator", default="https://orchestrator:8935")
    p.add_argument("--orchSecret", default=os.getenv("ORCH_SECRET"))
    p.add_argument("--runner-url", default="http://fal-app:8990")
    p.add_argument("--host", default="0.0.0.0")
    # Fallback price/capacity for the shared-app path (no catalog). Per-model
    # registration takes price and capacity from models.json instead.
    # SDK signature is price/currency/unit — NOT price_per_unit/pixels_per_unit.
    p.add_argument("--price", type=float, default=float(os.getenv("LR_PRICE", "0")))
    p.add_argument("--capacity", type=int, default=int(os.getenv("LR_CAPACITY", "4")))
    p.add_argument("--models", default=os.getenv("LR_MODELS_FILE"))
    args = p.parse_args()
    if not args.orchSecret or not args.orchSecret.strip():
        p.error("set ORCH_SECRET or pass --orchSecret")
    return args


def create_app(args, catalog, override=None, *, lease_s=LEASE_S, runner_options=None):
    # Imported here: runtime-app imports this module (as fal_app.py) without the gateway or this file.
    from multi_app_runner import MultiAppRunner

    # The size check compares a request's cost with the price this registration advertises and is paid, so each
    # entry carries that price (LR_PRICE_OVERRIDE included), not only the catalog's.
    capacity = capacity_overrides(os.getenv("LR_CAPACITY_OVERRIDES"))
    if catalog:
        catalog = {name: {**meta, "price": effective_price(meta, args.price, override)} for name, meta in catalog.items()}
        # Each model at its effective capacity before anything reads it: the shared apps run only models above 0 and
        # advertise the largest of theirs (review 2026-12-17).
        catalog = with_capacities(catalog, args.capacity, capacity)
    # Each model's capacity, as advertised on its base app, holds across all of its apps (ModelSlots); a model at 0
    # is refused on every app (a limit of 0 is never "unlimited").
    limits = {name: int(meta.get("capacity", args.capacity)) for name, meta in (catalog or {}).items()
              if model_key(name, meta) == name}
    sessions = fal_sessions(catalog, lease_s, capacities=limits)
    slots = sessions.slots
    unknown = sorted(set(capacity) - set(catalog))
    if unknown:
        log.warning("LR_CAPACITY_OVERRIDES names capabilities not in the catalog: %s", unknown)
    if override is not None:
        log.warning("LR_PRICE_OVERRIDE set: every capability is advertised at %s USD", override)

    # One runner carries every app (node >= v1.0.13: 256 runners, 1,024 apps per runner; LPA-819).
    runner = MultiAppRunner(args.orchestrator, args.orchSecret, **(runner_options or {}))
    sessions.standalone_offering = runner.offering
    app_models, static = {}, {}
    for name, meta in (catalog or {None: {}}).items():
        app_id = app_id_for(name, meta)
        if catalog:
            key = model_key(name, meta)
            app_models[app_id] = list(meta.get("shared_models") or {}) if meta.get("shared_tier") else [key]
            static[app_id] = int(meta.get("capacity", args.capacity))
        runner.add(app_id, {  # Livepeer: 1
            "runner_url": args.runner_url,
            "mode": "persistent",
            "status": "ready",
            "capacity": effective_capacity(name, meta, args.capacity, capacity) if not catalog
            else int(meta.get("capacity", args.capacity)),
            # per-call fixed price, matching echo-app/runners-offchain.json
            "price_info": {"price": effective_price(meta, args.price, override), "currency": "usd", "unit": "fixed"},
        })

    # Each heartbeat advertises the model's free slots, so node refuses (unpaid) what ModelSlots would refuse (paid).
    runner.live = live_admission(slots, app_models, static, runner.sessions)

    async def _on_startup(app: web.Application) -> None:
        await runner.start()

    async def _on_shutdown(app: web.Application) -> None:
        await sessions.close()

    async def _on_cleanup(app: web.Application) -> None:
        await runner.close()  # Livepeer: 2

    app = web.Application()
    app[SESSIONS_KEY] = sessions
    app[RUNNER_KEY] = runner
    add_fal_routes(app, sessions)
    app.router.add_get("/health", _handle_health)
    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)
    app.on_cleanup.append(_on_cleanup)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args()
    catalog = (
        _load_models(_MODELS_DEFAULT)
        if args.models is None
        else _load_models(args.models, required=True)
    )
    if catalog:
        # As runtime-app/entry.py: the flag selects the fleet's phase-2 variants; unset, the image serves what
        # agent-apps main served (its variants with main's check; LPA-850 owner decision 2026-12-15). Either way the
        # catalog's shared price-step apps (LPA-819 d2) are registered for the models it lists.
        variants = with_variants(catalog, size_variant_selection()) if size_variants_enabled() \
            else managed_variants(catalog)
        catalog = with_shared(variants, load_shared(_MODELS_DEFAULT if args.models is None else args.models))
    web.run_app(create_app(args, catalog, price_override()), host=args.host, port=8990)


if __name__ == "__main__":
    main()
