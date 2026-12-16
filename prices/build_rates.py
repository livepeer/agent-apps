#!/usr/bin/env python3
"""Build rates.json, the fal rate table the fleet prices its fal apps from (LPA-819 phase 2, decision D6).

    python prices/build_rates.py          # rewrite rates.json
    python prices/build_rates.py --check  # exit 1 if rates.json differs from a fresh build

Inputs (none is fetched): the model list in ../fal-app/models.json, and in inputs/:
  catalogue-prices.json             the provider cost per unit of every model (exported from the retired Agent)
  agent-tiers-and-pins.json         its per-tier rates, option add-ons, minimum units, fees and pins
  fal-input-schemas.json            fal's request schema: every parameter's default and allowed values (trimmed
                                    by build_schemas.trimmed; LPA-855 keeps no stored trimmed copy)
  phase1-variants.json              the phase-1 variant names (live since 2026-12-10), kept where a rung matches

For each model rates.json records the billing unit, the cost per unit (WITHOUT any margin: every
amount in the inputs is a provider cost, and the Agent adds AGENT_PRICE_MARKUP), the per-tier and per-option rates, fal's schema default for
each priced parameter (injected when a request omits it, so fal renders what was priced), how to read a
request's quantity, the largest quantity we allow, and the price ladder (each rung named by the job it is priced
at). sync_prices.py turns that into models.json `price` and `size` blocks; sdk-service and fal-app price every
request with size_variants.request_cost.

A rate, tier or default this builder cannot establish from the inputs is NEVER guessed. A whole model goes into
rates.json `exceptions` with the reason: it keeps today's base app and price (no regression, owner 2026-12-11).
A tier value with no rate goes into `unverified`: requests for it are refused (fail closed; none in 30 days).
Chosen limits (the largest duration, character count, num_images we allow when fal's schema sets none) are ours
and are listed with their reason under each model's `max_why`.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import size_variants as sv  # noqa: E402

INPUTS = HERE / "inputs"
MODELS = HERE.parent / "fal-app" / "models.json"
CATALOGUE = INPUTS / "catalogue-prices.json"
AGENT = INPUTS / "agent-tiers-and-pins.json"
SCHEMA = INPUTS / "fal-input-schemas.json"
PHASE1 = INPUTS / "phase1-variants.json"
RATES = HERE / "rates.json"

# Every app's price stays at or under this. One paid call carries at most 100 tickets x 3e13 wei = 0.003 ETH, $4.32
# at ETH $1,440 (plan section 3, decision D2 (a): no ceiling raise in this release); $4.25 leaves a margin.
MAX_APP_USD = 4.25
# Each fal host registers one runner per app, and livepeer/node's orchestrator registry holds at most 256
# (`maxRunners`, orchestrator/registry.go). The base apps plus every rung stay at or under this, 6 under the limit
# (owner, 2026-12-11); test_rates checks it the way fal-app registers them (with_variants).
MAX_APPS_PER_HOST = 250
# The rungs above each base app. Only these models get rungs; every other model keeps its base app alone, as on
# main. The 64 rung slots (250 less the 186 base apps) were spent by the 30-day underpaid dollars of
# docs/pricing/lpa-819-host-pay-audit-2026-12-11.md (livepeer-agent): each model's ladder was chosen to cut the
# most underpay (and then overpay, at half weight) over the audit's real jobs, re-priced job by job, at the
# durations and tiers those jobs actually use. Each entry is (quantity, tier value or None). Every listed model
# also gets a TOP rung at its largest job we can pay (MAX_APP_USD), added by _ladder, so a wider step only ever
# overpays: a job goes to the cheapest app that covers it, and a job above the top goes to the top (or the base).
# A rung at the job a phase-1 app name prices keeps that name (and its phase-1 rule).
LADDERS: dict[str, list[tuple]] = {
    # LPA-855 M4: new caps, no job history yet. The fewest rungs that keep every step within 5x (the Console
    # allocation rule test_rates checks), plus the top rung (15 s at 1080p) _ladder adds.
    "happywan-i2v": [(5, "720p"), (12, "1080p")],
    "happywan-t2v": [(5, "720p"), (12, "1080p")],
    "kling-45-i2v": [(15, "480p")],
    "kling-45-t2v": [(15, "480p")],
    # Billed seconds = the source video's (and, for edit, the output's, as long as the source) plus the new segment:
    # the quantity is the SUM (size_variants rule `sum`). Same steps as happywan-t2v, on the billed total.
    "happywan-edit": [(10, "720p"), (12, "1080p")],
    "happywan-extend": [(10, "720p"), (12, "1080p")],
    "happywan-ref2v": [(5, "720p"), (12, "1080p")],
    # Nano Banana 3: one app per resolution (owner design 2026-12-16), the 8K top rung added by _ladder.
    "nano-banana-3": [(1, "2K", "2k"), (1, "4K", "4k"), (1, "8K", "8k")],
    "nano-banana-3-edit": [(1, "2K", "2k"), (1, "4K", "4k"), (1, "8K", "8k")],
    "seedance-25-i2v": [(5, "480p"), (4, "720p"), (5, "720p"), (6, "720p")],
    "kling-o3-i2v": [(5, None), (6, None), (8, None), (10, None)],
    "seedance-25-t2v": [(4, "720p"), (6, "720p")],
    "veo-i2v": [(4, "4k")],  # $2.40: also covers 1080p 6 s, which main's phase-1 6s rule (720p/1080p only) would split
    "kling-o3-t2v": [(6, None), (10, None)],
    "seedance-25-ref2v": [(5, "480p")],
    "kling-v3-turbo-i2v": [(5, None), (6, None), (10, None)],
    "lipsync": [(6, None)],  # input seconds (the longer input); 30-day jobs 5.05 s
    "minimax-h3-ref2v": [(5, "768P"), (15, "768P")],
    "kling-v3-turbo-t2v": [(6, None), (10, None)],
    "mirelo-sfx": [(10, None), (18, None)],
    "seedance-mini-ref2v": [(6, None)],
    "minimax-h3-i2v": [(6, "768P"), (10, "768P")],
    "minimax-h3-t2v": [(6, "768P"), (10, "768P")],
    "sonilo-t2m": [(30, None), (60, None), (180, None)],
    "kling-o3-ref2v": [(6, None)],
    "h3-max-recast": [(5, "768P")],
    "veo-t2v": [(6, "1080p")],
    "ltx-q-t2v": [(145, None)],  # frames: 6.04 s at 24 fps
    "veo-transition": [],
    "ltx-25-t2v-fast": [(10, "1080p")],
    "ltx-q-i2v": [(145, None)],  # frames: 6.04 s at 24 fps
    "pixverse-transition": [(4, None)],
    "talking-head": [(6, None)],  # input seconds (the audio); 30-day jobs 5.1 s
    # fal bills a custom image_size and (edit) an omitted one at $0.075 (2K) and the 1K presets at $0.04 (never under
    # pay a host, never over charge a user; owner decision A on #15). A tier of "custom" is a {width, height} size; the
    # optional third item names the rung. The omitted size on edit has the same rate, so the same rung covers it.
    "qwen-image-3-edit": [(1, "custom", "2k")],
    "qwen-image-3-t2i": [(1, "custom", "2k")],
}

# Rungs at a model's DEFAULT request, placed only while the host stays at or under MAX_APPS_PER_HOST once every
# model has its top app (LPA-819 plan v5, design item 7: the LPA-850 over-bar sweep found these defaults paying the
# host the next rung up). In this order, the largest overpay per default job first: veo-t2v 720p 8 s ($1.20 paid
# $2.80), HappyWan 1080p 5 s ($1.00 paid $2.40), MiniMax H3 2K 5 s ($0.65 paid $1.95), PixVerse transition 5 s
# ($0.325 paid $0.975), Sonilo 90 s ($0.225 paid $0.451). Each is (model, quantity, tier value or None).
DEFAULT_RUNGS: list[tuple] = [
    ("veo-t2v", 8, "720p"),
    ("happywan-t2v", 5, "1080p"),
    ("happywan-i2v", 5, "1080p"),
    ("happywan-ref2v", 5, "1080p"),
    ("minimax-h3-t2v", 5, "2K"),
    ("minimax-h3-i2v", 5, "2K"),
    ("pixverse-transition", 5, None),
    ("sonilo-t2m", 90, None),
]

# A custom image_size, as a priced job (any width x height is one rate).
CUSTOM_SIZE = {"width": 1024, "height": 1024}

# Models billed per second of an INPUT file (sdk-service measures it before routing): the media parameters whose
# length the output follows. Lip sync follows the longer of its two inputs as an upper bound.
INPUT_SECONDS = {
    "lipsync": ["video_url", "audio_url"],
    "sync-lipsync-v3": ["audio_url"],  # an image animated for the length of the audio
    "veed-lipsync-v2": ["video_url", "audio_url"],
    "talking-head": ["audio_url"],
    "ltx-25-a2v-fast": ["audio_url"],
    "ltx-25-a2v-pro": ["audio_url"],
    "heygen-translate-precision": ["video_url"],
    "heygen-translate-speed": ["video_url"],
    "heygen-filler-removal": ["video_url"],
    "heygen-twin": ["audio_url"],
    "bria-video-bg-remove": ["video_url"],
    "bria-video-bg-remove-rt": ["video_url"],
    "pixelcut-video-bg-remove": ["video_url"],
    "h3-max-recast": ["video_url"],
    "h3-max-3d2v": ["video_url"],
    "nemotron-asr": ["audio_url"],
    "veed-clean-audio": ["audio_url"],
    "mirelo-sfx-inpaint": ["audio_url"],
}
# Models billed for their input video's seconds PLUS their output's (fal: "Billing includes the edited output, source
# video, and any additional reference video"): (inputs, output_follows). Extra reference videos are refused by
# fal-app (guard `reject`), so only the source is measured; an edit's output is as long as its source.
SUM_SECONDS = {
    "happywan-edit": (["video_url"], "video_url"),
    "happywan-extend": (["video_url"], None),
}
# Models with their own size parameter whose output may also follow an input: sized by the larger of the two.
ALSO_INPUT = {
    "sonilo-v2m": ["video_url"],
    "ray-32-reframe": ["video_url"],
    "bernini-r-edit": ["video_url"],
    "bernini-r-ref-edit": ["video_url"],
    "ltx-q-a2v": ["audio_url"],  # match_audio_length defaults to true: the audio decides the length
    "ltx-q-a2v-lora": ["audio_url"],
}
# Output megapixels follow an input image.
INPUT_MEGAPIXELS = {"flux-fill": ["image_url"]}
# The output's longest side is capped by a parameter (megapixels = side x side, rounded up).
SQUARE_PARAM = {"bernini-r-edit-image": "max_image_size"}
# Count-like parameters fal's price assumes at their default: a lower number is allowed, a higher one refused.
PINNED_COUNTS = ("num_samples", "upscale_factor")

# Models whose cost cannot be proven from the inputs. They are EXCEPTIONS (owner, 2026-12-11: no regression): they
# keep today's routing to their base app at today's price, and sdk-service logs `size unpriced` for each job.
UNVERIFIED_MODELS = {
    "nemotron-omni-audio": "billed per 1000 tokens including the input media's tokens, which a request cannot bound",
    "nemotron-omni-video": "billed per 1000 tokens including the input media's tokens, which a request cannot bound",
    "nemotron-omni-vision": "billed per 1000 tokens including the input media's tokens, which a request cannot bound",
    "marlin-video": "billed per 1000 tokens including the input video's tokens, which a request cannot bound",
    "seed-audio": "billed per second of generated speech, whose length follows the text and cannot be read from "
    "the request",
}

# Usage-billed models not offered until per-job pricing (LPA-819 plan v5, owner decision 3): fal bills them by usage
# a request cannot bound, so a fixed charge either overcharges the user or underpays the host. They stay registered
# (hosts on older images advertise them), and sync_prices.py marks each `"offered": false` in size_variants.json,
# which sdk-service reads to refuse them before any payment.
_COST_UNKNOWN = "cost unknown before the job runs (no provable size)"
_TOKEN_BOUND = "billed by tokens; the upper bound overcharges the user (until per-job pricing)"
NOT_OFFERED = {
    "bria-video-bg-remove-rt": _COST_UNKNOWN,
    "flux-3-draft-enhance": _COST_UNKNOWN,
    "gemini-text": _COST_UNKNOWN,
    "marlin-video": _COST_UNKNOWN,
    "nemotron-omni-audio": _COST_UNKNOWN,
    "nemotron-omni-video": _COST_UNKNOWN,
    "nemotron-omni-vision": _COST_UNKNOWN,
    "seed-audio": _COST_UNKNOWN,
    "wan-vace-outpaint": _COST_UNKNOWN,
    "whisper-word": _COST_UNKNOWN,
    "nemotron-omni": _TOKEN_BOUND,
    "nano-banana-3": _TOKEN_BOUND,
    "nano-banana-3-edit": _TOKEN_BOUND,
}

# Largest quantity we allow where fal's schema sets none (in the model's unit). Each with its reason.
CHOSEN_MAX = {
    # seconds
    "happywan-i2v": (15, "one shot is 3-15 s (creative rule); fal allows 45 s"),
    "happywan-t2v": (15, "one shot is 3-15 s (creative rule); fal allows 45 s"),
    "kling-45-i2v": (15, "one shot is 3-15 s (creative rule); fal allows 45 s"),
    "kling-45-t2v": (15, "one shot is 3-15 s (creative rule); fal allows 45 s"),
    "happywan-ref2v": (15, "one shot is 3-15 s (creative rule); fal allows 45 s"),
    # billed seconds: source plus output
    "happywan-edit": (30, "a 15 s source (one shot, creative rule) and its 15 s edit; fal allows 45 s of input"),
    "happywan-extend": (30, "a 15 s source plus a 15 s new segment (one shot each, creative rule)"),
    "grok-imagine-lite-i2v": (15, "one shot is 3-15 s (creative rule); 30-day max 15 s"),
    "grok-imagine-lite-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "grok-imagine-video": (15, "one shot is 3-15 s (creative rule)"),
    "grok-imagine-video-t2v": (15, "one shot is 3-15 s (creative rule); 30-day max 15 s"),
    "grok-imagine-video-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "minimax-h3-i2v": (15, "one shot is 3-15 s (creative rule)"),
    "minimax-h3-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "minimax-h3-ref2v": (15, "one shot is 3-15 s (creative rule); 30-day max 15 s"),
    "pixverse-i2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-transition": (15, "one shot is 3-15 s (creative rule)"),
    "h3-max-extend": (15, "one shot is 3-15 s (creative rule)"),
    "h3-max-insert": (15, "one shot is 3-15 s (creative rule)"),
    "ltx-extend": (15, "one shot is 3-15 s (creative rule)"),
    "pixelcut-loop": (15, "one shot is 3-15 s (creative rule)"),
    "sonilo-t2m": (600, "10 minutes of music; 30-day max 116 s"),
    "sonilo-v2m": (120, "music for a video of up to 2 minutes"),
    "mirelo-sfx": (60, "one minute of effects; 30-day max 18 s"),
    "mirelo-sfx-v2v": (30, "effects for a clip of up to 30 s; 30-day max 15 s"),
    "mirelo-sfx-extend": (30, "30 s appended"),
    "sfx": (30, "effects for a clip of up to 30 s"),
    "minimax-music-3": (240, "a 4-minute song; 30-day max 100 s"),
    # input-length seconds
    "lipsync": (60, "a one-minute clip; 30-day max 5 s"),
    "sync-lipsync-v3": (60, "a one-minute clip"),
    "veed-lipsync-v2": (60, "a one-minute clip"),
    "talking-head": (60, "a one-minute clip"),
    "ltx-25-a2v-fast": (30, "a 30 s clip"),
    "ltx-25-a2v-pro": (30, "a 30 s clip"),
    "heygen-translate-precision": (60, "a one-minute clip"),
    "heygen-translate-speed": (60, "a one-minute clip"),
    "heygen-filler-removal": (300, "a 5-minute clip"),
    "heygen-twin": (60, "a one-minute clip"),
    "bria-video-bg-remove": (60, "a one-minute clip"),
    "bria-video-bg-remove-rt": (60, "a one-minute clip"),
    "pixelcut-video-bg-remove": (60, "a one-minute clip"),
    "h3-max-recast": (15, "one shot is 3-15 s (creative rule); 30-day max 15 s"),
    "h3-max-3d2v": (15, "one shot is 3-15 s (creative rule)"),
    "nemotron-asr": (3600, "an hour of audio"),
    "veed-clean-audio": (3600, "an hour of audio"),
    "mirelo-sfx-inpaint": (30, "a 30 s clip"),
    # frames, in seconds
    "bernini-r-edit": (15, "one shot is 3-15 s (creative rule); 30-day max 15 s"),
    "bernini-r-ref-edit": (15, "one shot is 3-15 s (creative rule)"),
    "bernini-r-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "bernini-r-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "cosmos-3-i2v": (10, "10 s (30-day max 8 s)"),
    "wan-22-i2v-lora": (10, "10 s"),
    "wan-22-t2v-lora": (10, "10 s"),
    "wan-vace-outpaint": (15, "one shot is 3-15 s (creative rule)"),
}
FRAMES_MAX_DEFAULT = (15, "one shot is 3-15 s (creative rule); 30-day max 361 frames (15 s at 24 fps)")
CHARACTERS_MAX_DEFAULT = (5.0, "5,000 characters (30-day max 4,373)")
TOKENS_MAX = {"nemotron-omni": (16.0, "16,000 tokens in and out (30-day max 5,200)")}
MEGAPIXELS_MAX = {"flux-dev": 16.0, "flux-schnell": 16.0}
MEGAPIXELS_MAX_DEFAULT = (4.0, "4 megapixels in all (e.g. one 2048x2048 image, or four 1-megapixel images)")
COUNT_MAX = {"flux-dev": 4, "flux-schnell": 4}
COUNT_MAX_WHY = "num_images above 1 has no traffic in 30 days; refused rather than priced at 2-4x for every job"
PER_ITEM_MAX = 9  # minimax-h3-ref2v reference images (5 free)

def _norm(value) -> str:
    return str(value).strip().lower()


def _cost(unit_usd: float) -> float:
    """The provider cost per unit. Every amount in the inputs is a cost, without margin (LPA-855)."""
    return round(unit_usd, 10)


def _label(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower().replace(".", "p"))


class Unverified(Exception):
    pass


def _tiers(cap: str, row: dict, agent: dict, fields: dict):
    """(tier block, unpriced tier values) for a model priced by tier, else (None, [])."""
    table = agent["tiers"].get(cap)
    pin = agent["resolution_pins"].get(cap)
    tier_pin = agent["tier_pins"].get(cap)
    if not table:
        return None, []
    param = table["param"]
    rates = {_norm(k): _cost(v) for k, v in table["tiers"].items()}
    quoted = _norm(tier_pin["value"]) if tier_pin else _norm(pin) if pin else None
    if quoted and quoted not in rates:
        rates[quoted] = _cost(row["unit_usd"])
    allowed = fields.get(param, {}).get("enum")
    tier = {"param": param, "rates": {}}
    if allowed:
        for value in allowed:
            if _norm(value) in rates:
                tier["rates"][str(value)] = rates[_norm(value)]
    else:
        tier["rates"] = {k: v for k, v in rates.items()}
    if "custom_size_tier" in table:
        tier["custom"] = rates[_norm(table["custom_size_tier"])]
        # Presets are priced at the catalogue's quoted (default) rate.
        for value in allowed or []:
            tier["rates"].setdefault(str(value), _cost(row["unit_usd"]))
        if "default" not in fields.get(param, {}):
            tier["absent"] = tier["custom"]  # fal sizes to the input: priced as a custom size
    unpriced = [str(v) for v in allowed or [] if str(v) not in tier["rates"]]
    return tier, unpriced


def _duration_rule(cap: str, fields: dict, row: dict):
    """(rule, max, why) for a model billed per second with a duration-like parameter, else None."""
    for param in ("duration", "append_duration"):
        if param in fields:
            break
    else:
        return None
    f = fields[param]
    rule = {"kind": "duration", "param": param}
    if "default" in f:
        rule["default"] = f["default"]
    enum = f.get("enum")
    numbers = [sv._number(v) for v in enum or [] if sv._number(v) is not None]
    if numbers:
        # "auto" lets fal pick the length: its size is unknown (sdk-service routes it to the largest payable app).
        return rule, max(numbers), "fal's largest duration"
    if cap not in CHOSEN_MAX:
        raise Unverified(f"{param} has no maximum in fal's schema and none is chosen here")
    limit, why = CHOSEN_MAX[cap]
    return rule, limit, why


def _model(cap: str, entry: dict, row: dict, agent: dict, schema: dict) -> dict:
    fields = schema["fields"]
    unit = row["unit"]
    out: dict = {"unit": unit, "basis": row["cost_basis"], "catalogue_per_call_usd": row["per_call_usd"]}
    if row["cost_basis"] == "none":
        raise Unverified("the catalogue records no provider cost (cost_basis none)")
    tier, unpriced = _tiers(cap, row, agent, fields)
    cost: dict = {}
    if tier:
        cost["tier"] = tier
    defaults: dict = {}
    rule: dict
    if unit in ("second", "audio_seconds"):
        if cap in INPUT_SECONDS:
            rule = {"kind": "input", "inputs": INPUT_SECONDS[cap], "input_unit": "seconds"}
            limit, why = CHOSEN_MAX[cap]
        elif cap in SUM_SECONDS:
            inputs, follows = SUM_SECONDS[cap]
            rule = {"kind": "sum", "inputs": inputs, "input_unit": "seconds"}
            found = _duration_rule(cap, fields, row)
            if found is not None:
                rule["param"] = found[0]["param"]
                if "default" in found[0]:
                    rule["default"] = found[0]["default"]
                    defaults[rule["param"]] = rule["default"]
            if follows:
                rule["output_follows"] = follows
            limit, why = CHOSEN_MAX[cap]
        elif (found := _duration_rule(cap, fields, row)) is not None:
            rule, limit, why = found
            if "default" in rule:
                defaults[rule["param"]] = rule["default"]
        elif "num_frames" in fields and "frames_per_second" in fields:
            rule = {"kind": "frames", "param": "num_frames", "default": fields["num_frames"]["default"],
                    "fps": fields["frames_per_second"]["default"]}
            defaults["num_frames"] = fields["num_frames"]["default"]
            limit, why = CHOSEN_MAX.get(cap, FRAMES_MAX_DEFAULT)
        else:
            raise Unverified("billed per second, but no duration, frame count or input decides the length")
        if cap in ALSO_INPUT:
            rule["inputs"] = ALSO_INPUT[cap]
            rule["input_unit"] = "seconds"
        unit_usd = _cost(row["unit_usd"])
    elif unit == "1000_characters":
        param = "text" if "text" in fields else "prompt"
        if param not in fields:
            raise Unverified("billed per character, but fal's schema has no text or prompt parameter")
        rule = {"kind": "characters", "param": param}
        if "maxLength" in fields[param]:
            limit, why = fields[param]["maxLength"] / 1000.0, "fal's maxLength"
        else:
            limit, why = CHARACTERS_MAX_DEFAULT
        unit_usd = _cost(row["unit_usd"])
    elif unit == "1000_tokens":
        if cap not in TOKENS_MAX:
            raise Unverified("billed per 1000 tokens with no chosen maximum")
        max_tokens = fields.get("max_tokens", {}).get("default")
        if max_tokens is None:
            raise Unverified("billed per 1000 tokens, but fal's schema has no max_tokens default")
        rule = {"kind": "tokens", "default_max_tokens": max_tokens}
        defaults["max_tokens"] = max_tokens
        limit, why = TOKENS_MAX[cap]
        unit_usd = _cost(row["unit_usd"])
    elif unit == "megapixel":
        if cap in INPUT_MEGAPIXELS:
            rule = {"kind": "input", "inputs": INPUT_MEGAPIXELS[cap], "input_unit": "megapixels",
                    "per_count": True, "default_num_images": 1}
        elif cap in SQUARE_PARAM:
            name = SQUARE_PARAM[cap]
            rule = {"kind": "megapixels", "square_param": name, "default_square": fields[name]["default"]}
            defaults[name] = fields[name]["default"]
        else:
            size = fields.get("image_size", {})
            if "default" not in size:
                raise Unverified("billed per megapixel, but fal's schema has no default image_size")
            rule = {"kind": "megapixels", "default_image_size": size["default"]}
            defaults["image_size"] = size["default"]
        if "num_images" in fields:
            rule["default_num_images"] = fields["num_images"]["default"]
            defaults["num_images"] = fields["num_images"]["default"]
            out["max_count"] = COUNT_MAX.get(cap, 1)
            out["max_count_why"] = COUNT_MAX_WHY if cap not in COUNT_MAX else "four images (fal's usual limit)"
        else:
            out["max_count"] = 1
        if cap in MEGAPIXELS_MAX:
            limit, why = MEGAPIXELS_MAX[cap], "16 megapixels (the phase-1 --16mp variant)"
        else:
            limit, why = MEGAPIXELS_MAX_DEFAULT
        unit_usd = _cost(row["unit_usd"])
    elif unit == "image":
        if "num_images" in fields:
            rule = {"kind": "count", "default_num_images": fields["num_images"]["default"]}
            defaults["num_images"] = fields["num_images"]["default"]
            limit, why = 1, COUNT_MAX_WHY
            out["max_count"] = 1
        else:
            rule = {"kind": "fixed"}
            limit, why = 1, "one image per call"
        unit_usd = _cost(row["unit_usd"])
    elif unit in ("mesh", "call", "track", "video"):
        rule = {"kind": "fixed"}
        limit, why = 1, f"one {unit} per call"
        unit_usd = _cost(row["unit_usd"])
    else:
        raise Unverified(f"billing unit {unit!r} has no sizing rule")

    for name in rule.get("inputs") or []:
        if name not in fields:
            raise Unverified(f"input {name} is not a parameter in fal's schema")

    # Option add-ons (meshy): the add-on applies when the parameter has the listed value.
    options = []
    for o in agent["option_surcharges"].get(cap, []):
        if "default" not in fields.get(o["param"], {}):
            raise Unverified(f"option {o['param']} has no default in fal's schema")
        options.append({"param": o["param"], "when": o["when"], "usd": round(o["usd"], 10)})
        defaults[o["param"]] = fields[o["param"]]["default"]
    if options:
        cost["options"] = options
        # The display price is quoted with no add-on; the catalogue's default call is the unit price plus the
        # add-ons active at fal's defaults. Take the unit price from the smallest and default calls instead, and
        # check them against each other below.
        active = sum(o["usd"] for o in options if fields[o["param"]]["default"] == o["when"])
        unit_usd = round(row["default_per_call_usd"] - active, 10)
    if cap in agent["per_request_fees"]:
        cost["fee_usd"] = round(agent["per_request_fees"][cap], 10)
    if cap in agent["min_billed_units"]:
        cost["min_units"] = agent["min_billed_units"][cap]
    if cap in agent["reference_surcharges"]:
        ref = agent["reference_surcharges"][cap]
        cost["per_item"] = {"param": ref["param"], "free": ref["free"],
                            "usd_each": round(ref["usd_each"], 10),
                            "max": fields.get(ref["param"], {}).get("maxItems", PER_ITEM_MAX)}
    pinned = {}
    for name in PINNED_COUNTS:
        if "default" in fields.get(name, {}):
            pinned[name] = fields[name]["default"]
            defaults[name] = fields[name]["default"]
    if pinned:
        cost["pinned"] = pinned
    if not tier:
        cost["unit_usd"] = unit_usd
    else:
        param = tier["param"]
        if "default" in fields.get(param, {}):
            defaults[param] = fields[param]["default"]
            if sv._tier_rate(tier, fields[param]["default"]) is None:
                raise Unverified(f"fal's default {param}={fields[param]['default']!r} has no established rate")
        elif "absent" not in tier:
            raise Unverified(f"{param} has no default in fal's schema, so an omitted {param} cannot be priced")
    out.update({"rule": rule, "cost": cost, "defaults": dict(sorted(defaults.items())), "max": limit,
                "max_why": why})
    if unpriced:
        out["unpriced_tiers"] = unpriced
    return out


def _size(rec: dict) -> dict:
    """The size block request_cost reads, from a rates.json model record."""
    size = {k: rec[k] for k in ("rule", "cost", "defaults", "max", "tier_max") if k in rec}
    if "max_count" in rec:
        size["max_count"] = rec["max_count"]
    return size


def _quantities(rec: dict) -> list[float]:
    rule, limit = rec["rule"], float(rec["max"])
    kind = rule["kind"]
    if kind in ("fixed",):
        return [1.0]
    if kind == "count":
        return [float(n) for n in range(1, int(rec.get("max_count", 1)) + 1)]
    if kind == "duration" and rule.get("param") and rec.get("quantities"):
        return sorted({float(n) for n in rec["quantities"]})
    if kind == "characters":
        return [round(n / 10, 1) for n in range(1, int(limit * 10) + 1)]
    if kind == "tokens":
        return [float(n) for n in range(1, int(limit) + 1)]
    if kind in ("megapixels",) or rule.get("input_unit") == "megapixels":
        return [float(n) for n in range(1, int(limit) + 1)]
    step = 1 if limit <= 60 else 5 if limit <= 300 else 10 if limit <= 600 else 60
    values = [float(n) for n in range(step, int(limit) + 1, step)]
    if limit not in values:
        values.append(float(limit))
    low = [float(n) for n in range(1, step)]
    return sorted(set(low + values))


def _jobs(rec: dict):
    """Every job the model allows, as (cost, quantity, args): the quantity grid x tiers x options x items."""
    size = _size(rec)
    cost = rec["cost"]
    tier = cost.get("tier")
    tier_values = [None] + list(tier["rates"]) if tier else [None]
    if tier and isinstance(tier.get("custom"), (int, float)):
        tier_values.append(dict(CUSTOM_SIZE))  # a custom image_size {width, height} has its own rate
    options = cost.get("options") or []
    option_sets = list(itertools.product(*[[None, o["when"]] for o in options])) or [()]
    item = cost.get("per_item")
    items = range(0, int(item["max"]) + 1) if item else [None]
    rule = rec["rule"]
    for q, t, opts, n in itertools.product(_quantities(rec), tier_values, option_sets, items):
        args: dict = {}
        if t is not None:
            args[tier["param"]] = t
        for o, value in zip(options, opts):
            if value is not None:
                args[o["param"]] = value
        if n is not None:
            args[item["param"]] = ["x"] * n
        if rule["kind"] == "count":
            args["num_images"] = int(q)
        c, _, reason = sv.request_cost(size, args, quantity=q)
        if reason is None:
            yield c, q, args


def _price(c: float) -> float:
    return math.ceil(round(c * 1e6, 4)) / 1e6


def _job_label(rec: dict, q: float, args: dict) -> str:
    """The rung's label (letters and digits only), or "" when the job has no short name: it is named by price."""
    label = _job_name(rec, q, args)
    return label if re.fullmatch(r"[a-z0-9]+", label) else ""


def _job_name(rec: dict, q: float, args: dict) -> str:
    rule = rec["rule"]
    kind = rule["kind"]
    tier = rec["cost"].get("tier")
    default_tier = rec["defaults"].get(tier["param"]) if tier else None
    t = args.get(tier["param"]) if tier else None
    shown = t if t is not None else default_tier
    prefix = (_label(str(shown)) if shown is not None else "auto") if tier else ""  # auto: fal sizes to the input
    if any(o["param"] in args for o in rec["cost"].get("options") or []) or (
        rec["cost"].get("per_item") and args.get(rec["cost"]["per_item"]["param"])
    ):
        return ""  # named by price
    if kind in ("duration", "frames", "input", "sum") and rule.get("input_unit") != "megapixels":
        return f"{prefix}{q:g}s"
    if kind == "characters":
        return f"{prefix}{round(q * 1000)}c"
    if kind == "tokens":
        return f"{prefix}{q:g}kt"
    if kind == "megapixels" or rule.get("input_unit") == "megapixels":
        return f"{prefix}{q:g}mp"
    if kind == "count":
        return f"{prefix}{q:g}x"
    return prefix


def _rung(cap: str, rec: dict, quantity: float, tier, label: str | None = None) -> dict:
    """A LADDERS entry as a priced rung. A frames model's entry is a frame count, priced at the model's fps."""
    if tier == "custom":
        tier = dict(CUSTOM_SIZE)
    args = {rec["cost"]["tier"]["param"]: tier} if tier is not None else {}
    q = float(quantity)
    if rec["rule"]["kind"] == "frames":
        q = q / float(rec["rule"]["fps"])
    c, _, reason = sv.request_cost(_size(rec), args, quantity=q)
    if reason or c is None:
        raise SystemExit(f"{cap}: rung {quantity} {tier} cannot be priced ({reason})")
    if c > MAX_APP_USD + sv.EPSILON:
        raise SystemExit(f"{cap}: rung {quantity} {tier} costs ${c:.4f}, above the ${MAX_APP_USD} we can pay")
    return {"_price": _price(c), "quantity": q, "args": args, **({"label": label} if label else {})}


def _ladder(cap: str, rec: dict, jobs: list, base: float, kept: list[dict]) -> list[dict]:
    """The model's rungs above its base: its LADDERS entries plus a top rung at its largest payable job. A rung
    priced exactly as a phase-1 app name keeps that name and its phase-1 max; other phase-1 names are dropped (a
    host that no longer advertises one is skipped by every sdk-service, which then uses the base app)."""
    out = [_rung(cap, rec, *entry) for entry in LADDERS[cap]]
    payable = [j for j in jobs if j[0] <= MAX_APP_USD + sv.EPSILON]
    if payable:
        c, q, args = max(payable, key=lambda j: (j[0], -len(j[2]), j[1]))
        if not any(abs(r["_price"] - _price(c)) <= sv.EPSILON for r in out):
            out.append({"_price": _price(c), "quantity": q, "args": args})
    names = {(round(k["_price"], 6), k["quantity"], json.dumps(k["args"], sort_keys=True)): k for k in kept}
    rungs = []
    for r in sorted(out, key=lambda r: r["_price"]):
        if r["_price"] <= base + sv.EPSILON:
            raise SystemExit(f"{cap}: rung {r['quantity']:g} {r['args']} is not above the base app's price")
        rungs.append(names.get((round(r["_price"], 6), r["quantity"], json.dumps(r["args"], sort_keys=True)), r))
    labels: set = set()
    final = []
    for r in rungs:
        label = r.get("label") or _job_label(rec, r["quantity"], r["args"])
        if not label or label in labels:
            label = f"{label}c{math.ceil(r['_price'] * 100 - 1e-9)}"
        labels.add(label)
        final.append({"label": label, "quantity": r["quantity"], "args": r["args"],
                      **({"phase1_max": r["phase1_max"]} if "phase1_max" in r else {})})
    return final


def _kept(cap: str, phase1: list, rec: dict) -> list[dict]:
    """The phase-1 variants of this model, each re-priced at the job its label names."""
    out = []
    for v in phase1:
        args = dict(v.get("tier") or {})
        q = float(v["max"])
        if rec["rule"]["kind"] == "count":
            args["num_images"] = int(q)
        # Priced with our limits off: a phase-1 name above today's max (seedance-25 20 s) matches no rung and is
        # dropped by _ladder, as any phase-1 name whose job no rung prices.
        c, _, reason = sv.request_cost(_size(rec), args, quantity=q, limits=False)
        if reason:
            raise SystemExit(f"{cap}--{v['label']}: the kept variant cannot be priced ({reason})")
        out.append({"label": v["label"], "quantity": q, "args": args, "_price": _price(c), "phase1_max": q})
    return out


def _tier_jobs(rec: dict, tier_value) -> dict[float, float]:
    """{quantity: the most expensive job at it} at one tier value (None: fal's default tier), over every option and
    item count, with our limits off (the max being chosen is what is in question)."""
    size = {k: v for k, v in _size(rec).items() if k not in ("tier_max",)}
    cost = rec["cost"]
    options = cost.get("options") or []
    option_sets = list(itertools.product(*[[None, o["when"]] for o in options])) or [()]
    item = cost.get("per_item")
    items = range(0, int(item["max"]) + 1) if item else [None]
    tier = cost.get("tier")
    out: dict[float, float] = {}
    for q, opts, n in itertools.product(_quantities(rec), option_sets, items):
        args: dict = {}
        if tier_value is not None:
            args[tier["param"]] = tier_value
        for o, value in zip(options, opts):
            if value is not None:
                args[o["param"]] = value
        if n is not None:
            args[item["param"]] = ["x"] * n
        if rec["rule"]["kind"] == "count":
            args["num_images"] = int(q)
        c, _, reason = sv.request_cost(size, args, quantity=q)
        if reason is None:
            out[q] = max(out.get(q, 0.0), c)
    return out


def _fit_payment(cap: str, rec: dict) -> None:
    """Lower the model's `max` (and, where only some tiers are too dear, set `tier_max`) so its biggest allowed job
    costs at most MAX_APP_USD, the most one payment carries (LPA-819 plan v5, design item 5). The largest allowed
    quantity at each tier is the largest on the model's grid (fal's enum, or whole units) whose every job there, and
    below, fits. A tier where not even the smallest job fits is an error: no such tier exists today."""
    tier = rec["cost"].get("tier")
    values = list(tier["rates"]) if tier else [None]
    if tier and isinstance(tier.get("custom"), (int, float)):
        values.append(dict(CUSTOM_SIZE))
    limit = float(rec["max"])
    fits: dict = {}
    for value in values:
        jobs = _tier_jobs(rec, value)
        best = None
        for q in sorted(jobs):
            if jobs[q] > MAX_APP_USD + sv.EPSILON:
                break
            best = q
        if best is None:
            raise SystemExit(f"{cap}: no job at {value!r} fits one payment (${MAX_APP_USD})")
        fits[json.dumps(value)] = (value, best)
    if all(best >= limit - sv.EPSILON for _, best in fits.values()):
        return
    new_max = max(best for _, best in fits.values())
    rec["max_lowered_from"] = rec["max"]
    rec["max"] = int(new_max) if float(new_max).is_integer() and isinstance(rec["max"], int) else new_max
    rec["max_why"] = (f"{rec['max_why']}; lowered from {rec['max_lowered_from']:g} so the biggest job fits one "
                      f"payment (${MAX_APP_USD}, LPA-819 v5)")
    tier_max = {str(value): best for value, best in fits.values()
                if isinstance(value, str) and best < new_max - sv.EPSILON}
    if any(not isinstance(value, str) and best < new_max - sv.EPSILON for value, best in fits.values()):
        raise SystemExit(f"{cap}: a custom or default-only tier needs a lower max than the others")
    if tier_max:
        rec["tier_max"] = dict(sorted(tier_max.items()))


def _biggest_job(rec: dict) -> tuple[float, float, dict]:
    """(cost, quantity, args) of the most expensive job the model allows."""
    return max(_jobs(rec), key=lambda j: (j[0], -len(j[2]), j[1]))


def _top_rung(cap: str, rec: dict) -> dict:
    """A variant at the model's biggest allowed job (option (a)), labelled by the job, else by its price."""
    c, q, args = _biggest_job(rec)
    label = _job_label(rec, q, args) or f"c{math.ceil(_price(c) * 100 - 1e-9)}"
    return {"label": label, "quantity": q, "args": args}


def active_app_count(models: dict, recs: dict) -> int:
    """The apps a fal host registers, counted as fal-app's with_variants counts them: one base app per active model
    (capacity not 0) and one per rung of each active, priced model."""
    n = 0
    for cap, entry in models["models"].items():
        if entry.get("capacity") == 0:
            continue
        n += 1 + len((recs.get(cap) or {}).get("apps") or [])
    return n


def _place_top_apps(models: dict, recs: dict, not_offered: set) -> None:
    """Give every priced model an app whose price covers its biggest allowed job (LPA-819 plan v5, design item 7).

    A model with rungs already has a top rung at its largest payable job (_ladder). A model with its base app alone
    whose base price is below that job gets either (a) a new top variant, while the host stays at or under
    MAX_APPS_PER_HOST apps, or else (c) a base price raised to that job's cost (small jobs then overpay). The (a)
    slots go first to offered models, by how much (c) would overpay the default request: the gap between the top
    price and the base price, when the base covers the default request (when it does not, (a) and (c) pay the same,
    so a slot buys nothing). Existing app names never change: only new names are added."""
    need = []
    for cap, rec in recs.items():
        if models["models"][cap].get("capacity") == 0:
            continue
        top_cost = _biggest_job(rec)[0]
        if rec["apps"]:
            rec["top_app"] = "ladder"
            continue
        base = float(rec["base"]["price"])
        if sv.covers(base, top_cost):
            rec["top_app"] = "base"
            continue
        default_cost, _, reason = sv.request_cost(_size(rec), {})
        covers_default = reason is None and sv.covers(base, default_cost)
        gap = (_price(top_cost) - base) if covers_default else 0.0
        need.append((cap not in not_offered, gap, cap, top_cost))
    slots = MAX_APPS_PER_HOST - active_app_count(models, recs)
    for offered, gap, cap, top_cost in sorted(need, key=lambda n: (not n[0], -n[1], n[2])):
        rec = recs[cap]
        if slots > 0 and gap > 0:
            rec["apps"] = [_top_rung(cap, rec)]
            rec["top_app"] = "a"
            slots -= 1
        else:
            rec["base"] = {"rule": "the biggest allowed job (no app slot left for a top variant)",
                           "price": _price(top_cost),
                           "catalogue_price": rec["base"].get("catalogue_price", rec["base"]["price"])}
            rec["top_app"] = "c"


def _place_default_rungs(models: dict, recs: dict) -> None:
    """Add DEFAULT_RUNGS, in order, while a slot is left under MAX_APPS_PER_HOST. A rung priced as one the model
    already has, or not above its base, is skipped (it would pay the same app)."""
    for cap, quantity, tier in DEFAULT_RUNGS:
        if active_app_count(models, recs) >= MAX_APPS_PER_HOST:
            return
        rec = recs[cap]
        r = _rung(cap, rec, quantity, tier)
        prices = {round(_job_cost(rec, a), 6) for a in rec["apps"]} | {round(float(rec["base"]["price"]), 6)}
        if round(r["_price"], 6) in prices or r["_price"] <= float(rec["base"]["price"]) + sv.EPSILON:
            continue
        labels = {a["label"] for a in rec["apps"]}
        label = _job_label(rec, r["quantity"], r["args"])
        if not label or label in labels:
            label = f"{label}c{math.ceil(r['_price'] * 100 - 1e-9)}"
        rec["apps"].append({"label": label, "quantity": r["quantity"], "args": r["args"]})
        rec["apps"].sort(key=lambda a: _job_cost(rec, a))
        rec.setdefault("default_rungs", []).append(label)


def _job_cost(rec: dict, app: dict) -> float:
    c, _, reason = sv.request_cost(_size(rec), dict(app["args"]), quantity=float(app["quantity"]))
    if reason:
        raise SystemExit(f"a rung cannot be priced ({reason}): {app}")
    return _price(c)


def build(models: dict, catalogue: dict, agent: dict, schema: dict, phase1: dict) -> dict:
    """rates.json from the inputs."""
    prices, unpriced = catalogue["prices"], catalogue["unpriced"]
    missing = sorted(set(NOT_OFFERED) - set(models["models"]))
    if missing:
        raise SystemExit(f"NOT_OFFERED names capabilities the catalog lacks: {missing}")
    out_models: dict = {}
    unverified: dict = {}  # tier values with no rate: refused
    exceptions: dict = {}  # whole models with no provable cost: today's base app, logged
    for cap in sorted(models["models"]):
        entry = models["models"][cap]
        if cap in unpriced:
            if cap in phase1["models"]:
                raise SystemExit(f"{cap}: a phase-1 variant model has no catalogue price")
            exceptions[cap] = f"no catalogue price: {unpriced[cap]}"
            continue
        if cap not in schema["caps"]:
            exceptions[cap] = "not in fal's schema snapshot, so its defaults cannot be checked"
            continue
        if cap in UNVERIFIED_MODELS:
            exceptions[cap] = UNVERIFIED_MODELS[cap]
            continue
        try:
            rec = _model(cap, entry, prices[cap], agent, schema["caps"][cap])
        except Unverified as exc:
            exceptions[cap] = str(exc)
            continue
        f = schema["caps"][cap]["fields"]
        if rec["rule"]["kind"] == "duration" and f.get(rec["rule"]["param"], {}).get("enum"):
            rec["quantities"] = [sv._number(v) for v in f[rec["rule"]["param"]]["enum"] if sv._number(v) is not None]
        _fit_payment(cap, rec)
        for value in rec.get("unpriced_tiers", []):
            unverified[f"{cap} {rec['cost']['tier']['param']}={value}"] = (
                "no established rate for this tier value: requests for it are refused")
        jobs = list(_jobs(rec))
        if not jobs:
            exceptions[cap] = "no allowed job can be priced"
            continue
        catalogue_base = prices[cap]["per_call_usd"]
        kept = _kept(cap, phase1["models"].get(cap, []), rec)
        # Every base app keeps today's price, the catalogue's smallest call (no regression, owner 2026-12-11):
        # larger jobs are covered by rungs only. A catalogue price that is a cost rounded DOWN to the micro-dollar
        # (illusion-diffusion: $0.038095 for $0.0380952) is rounded up instead, so it covers that call.
        smallest = min(j[0] for j in jobs)
        if catalogue_base < _price(smallest) and smallest <= catalogue_base + 1e-6:
            rec["base"] = {"rule": "catalogue smallest call, rounded up to the micro-dollar",
                           "price": _price(smallest), "catalogue_price": catalogue_base}
        else:
            rec["base"] = {"rule": "catalogue smallest call", "price": catalogue_base}
        rec["apps"] = _ladder(cap, rec, jobs, catalogue_base, kept) if cap in LADDERS else []
        if cap in phase1.get("rules", {}) and any("phase1_max" in a for a in rec["apps"]):
            # Main's phase-1 rule: its app names take only jobs main's check accepts, and accept all of them.
            rec["phase1_rule"] = phase1["rules"][cap]
        out_models[cap] = rec
    _place_top_apps(models, out_models, set(NOT_OFFERED))
    _place_default_rungs(models, out_models)
    return {
        "_what": "The fal rate table the fleet prices its fal apps from (LPA-819 phase 2). Costs are fal's, "
        "WITHOUT the Agent's margin. Generated by build_rates.py; sync_prices.py turns it into models.json "
        "prices and size blocks. Never edit a number here by hand: change an input and rebuild.",
        "_inputs": {
            "catalogue": catalogue["_source"],
            "agent_tables": "prices/inputs/agent-tiers-and-pins.json",
            "fal_schema": schema["_source"],
        },
        "_policy": {
            "max_app_usd": MAX_APP_USD,
            "max_apps_per_host": MAX_APPS_PER_HOST,
            "apps_per_host": active_app_count(models, out_models),
            "not_offered": dict(sorted(NOT_OFFERED.items())),
            "ladders": {k: [list(e) for e in v] for k, v in sorted(LADDERS.items())},
        },
        "models": out_models,
        "unverified": dict(sorted(unverified.items())),
        "exceptions": dict(sorted(exceptions.items())),
    }


def render(doc: dict) -> str:
    return json.dumps(doc, indent=1, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail instead of writing when rates.json differs")
    args = parser.parse_args(argv)
    load = lambda p: json.loads(p.read_text())  # noqa: E731
    import build_schemas  # noqa: PLC0415 (it imports size_variants too; loaded only when building)

    full = load(SCHEMA)
    schema = {"caps": build_schemas.trimmed(full),
              "_source": {"path": "prices/inputs/fal-input-schemas.json", "source": full["source"]}}
    want = render(build(load(MODELS), load(CATALOGUE), load(AGENT), schema, load(PHASE1)))
    current = RATES.read_text() if RATES.exists() else ""
    if current == want:
        return 0
    if args.check:
        print("rates.json differs from a fresh build; run build_rates.py", file=sys.stderr)
        return 1
    RATES.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
