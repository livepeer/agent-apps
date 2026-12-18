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
  rungs-v5.json                     each offered model's apps (base price and variants), placed from 30 days of
                                    fal jobs by place_rungs.py (LPA-819 plan v5); checked here against the costs

For each model rates.json records the billing unit, the cost per unit (WITHOUT any margin: every
amount in the inputs is a provider cost, and the Agent adds AGENT_PRICE_MARKUP), the per-tier and per-option rates, fal's schema default for
each priced parameter (injected when a request omits it, so fal renders what was priced), how to read a
request's quantity, the largest quantity we allow, and its apps (each variant named by the job it is priced at). sync_prices.py turns that into models.json `price` and `size` blocks; sdk-service and fal-app price every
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

# Every app's price stays at or under this, the most one paid call can carry: the signer pays up to $16 a call
# (simple-infra agent-fleet/render/signer.py MAX_FIXED_PRICE), and on node v1.0.13 the ticket ceilings pay 0.015 ETH
# a call ($15 at ETH >= $1,000). A job that costs more is above max (the Agent repairs it down).
MAX_APP_USD = 15.00
# livepeer/node's orchestrator registry (orchestrator/registry.go) holds at most 256 RUNNERS (`maxRunners`) and, since
# node#132 (v1.0.13), at most 1,024 APPS per orchestrator and 1,024 per runner; a fal host registers many apps per
# runner (agent-apps#25). The 1,024 also count every other app on the same orchestrator and apps still draining after
# a deploy. On simple-infra origin/main (agent-fleet/fleet_hosts.py, ORCHESTRATOR_RUNNERS = ("fal-app",)) the
# orchestrator and orchestrator-2 VMs register fal-app alone (tool-app and tool-ffmpeg run on the tool VMs, which
# register with their own node), so 0 non-fal apps: 1,024 - 0 - 64 headroom = 960. Needs node >= v1.0.13.
NODE_MAX_APPS = 1024
NON_FAL_APPS_ON_ORCHESTRATOR = 0
APP_HEADROOM = 64
MAX_APPS_PER_HOST = NODE_MAX_APPS - NON_FAL_APPS_ON_ORCHESTRATOR - APP_HEADROOM  # 960
# Each model's apps (LPA-819 plan v5, design item 7), chosen by prices/place_rungs.py and written to
# inputs/rungs-v5.json, which this builder reads (the 30-day job history itself is not committed). Every offered,
# priced model keeps its base price and gets one app at its biggest allowed job; then the fewest rungs that meet the
# host-pay rule (RULE_RATIO, below) for every model, owner 2026-12-16 (among equal counts, the least 30-day overpay);
# then rungs that cut the 30-day overpay, while they are worth a slot. A rung may be cheaper than the base app
# (`storyboard/fal-<cap>`); the variants (`--<label>`) are each priced at one job. A model not offered
# (NOT_OFFERED), an exception, or a retired cap keeps main's base price alone.
RUNGS = INPUTS / "rungs-v5.json"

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
    "muse-video-2-v2v": (["video_urls"], None),
    "muse-video-2-extend": (["video_url"], None),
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
    # nano-banana-3 and nano-banana-3-edit were here until owner 2026-12-16 ("offer, measured price"): offered at 1K
    # only, at the fal cost measured on staging; 2K/4K/8K are unpriced and refused before payment.
}

# fal's REAL bill (LPA-819 fal-billing eval, 2026-12-17: lpa850/release/fal-billing/eval/before/results.md, 15 staging
# jobs against fal's own usage; fal's model pages read 2026-12-17). Where fal's rule is unclear the HIGHER reading is
# taken, so no host is paid less than fal bills; each is said below.
#
# HappyWan (all five endpoints): fal.ai/models/alibaba/happy-wan/*: $0.05/s 480p, $0.10/s 720p, $0.20/s 1080p, and
# "Limited-time offer: Get 50% off this endpoint until January 14, 2027 at 00:00 UTC" (staging bill: 480p $0.025/s).
# The offer is a dated rate: the cost function applies it until that instant and the list rate from then on, by
# itself (size_variants `offer`). The page's 00:00 UTC is taken over 23:59 (the earlier end: never below fal).
HAPPYWAN = ("happywan-edit", "happywan-extend", "happywan-i2v", "happywan-ref2v", "happywan-t2v",
            "happywan-prime-i2v", "happywan-prime-ref2v", "happywan-prime-t2v")
HAPPYWAN_OFFER = {"factor": 0.5, "until": "2027-01-14T00:00:00Z", "until_unix": 1799884800,
                  "source": "fal.ai/models/alibaba/happy-wan: 50% off until January 14, 2027 at 00:00 UTC"}
# The apps are priced, and the build checked, at the list rate (a date after every offer), so the build does not
# depend on the day it runs; check_rule checks each offer's side too.
BUILD_CLOCK = sv.LIST_CLOCK  # 2100-01-01T00:00:00Z
# Output-billed models (fal bills seconds of ITS output). fal-ai/sync-lipsync/v3: sync_mode cut_off (fal's default)
# ends the output at the SHORTER input (staging: 3.04 s video + 2.22 s audio -> 2.25 s billed); the other modes
# (loop, bounce, silence, remap) keep the longer one (the higher reading: no page says how they bill). Every output
# is a little longer than the input it follows (frame rounding; staging: lipsync +0.03 s, omnihuman 2.22 -> 2.28 s,
# sonilo 5.042 -> 5.143 s, exactly 2.0% more): no page states the padding, so a margin above what was seen is added.
COMBINE = {"lipsync": {"param": "sync_mode", "default": "cut_off", "min_when": ["cut_off"]}}
OUTPUT_PAD = {
    "lipsync": ({"s": 0.1}, "one frame at 10 fps or more (staging: +0.03 s)"),
    "sync-lipsync-v3": ({"s": 0.1}, "one frame at 10 fps or more (staging: output 0.02 s SHORTER than the audio)"),
    "talking-head": ({"s": 0.25}, "up to six frames at 25 fps (staging: 2.22 s audio -> 2.28 s output)"),
    "sonilo-v2m": ({"s": 0.1, "ratio": 0.03}, "3% (staging: 5.042 s -> 5.143 s per sample, 2.0%), at least 0.1 s"),
}
# luma/agent/ray/v3.2/reframe: "billed per started source second: $0.06/s at 540p, $0.12/s at 720p and $0.36/s at
# 1080p" (the page; fal's pricing API says $0.03/s at 540p, the page is higher and is used). The requested duration
# is not billed (staging: 3.04 s source, duration 5s -> 4 s billed).
SOURCE_STARTED_SECONDS = ("ray-32-reframe",)
# nvidia/cosmos-3-super/image-to-video: "$0.05 per second of generated video, rounded up to the next whole second".
WHOLE_SECONDS = ("cosmos-3-i2v",)
# fal-ai/ltx-2.3-quality/*: "$0.0024075 per megapixel of generated video data (width x height x frames), rounded up".
# fal bills frames, not seconds (frames_per_second does not change the bill): the quantity stays seconds at fal's 24
# fps (num_frames / 24), and each resolution's rate is width x height x 24 megapixels a second. Presets are fal's image
# sizes (staging: landscape_16_9 = 1024 x 576); a {width, height} size is priced by its pixels. "auto" (sized from the
# input; no page says to what) is priced at 1920 x 1080, above every preset and the 1536 x 896 ingredient default:
# the higher reading, unmeasured (an auto job may be charged up to 2x its bill until a staging check fixes it).
LTX_MP_USD = 0.0024075
LTX_AUTO = (1920, 1080)
LTX_FRAMES = ("ltx-q-a2v", "ltx-q-a2v-lora", "ltx-q-extend", "ltx-q-hdr", "ltx-q-hdr-lora", "ltx-q-i2v",
              "ltx-q-i2v-lora", "ltx-q-ingredient", "ltx-q-ref2v", "ltx-q-ref2v-lora", "ltx-q-t2v", "ltx-q-t2v-lora")
# bytedance/seedance-2.5/*: "tokens = (output_height * output_width * duration_seconds * 24) / 1024", "$0.0214 per
# 1000 tokens" at 480p and 720p, with the page's output sizes per aspect ratio (below). "auto" (the model picks the
# ratio) is priced at the largest. 1080p ($0.0234) and 4K ($0.0094) list no output size: still unpriced (refused).
# The staging 16:9 480p output was 854 x 480, below the page's 864 x 496: the page (higher) is used.
# bytedance/seedance-2.6/* (2026-12-18): "$0.0226 per 1,000 tokens for 720p" (1080p $0.0248, 4K $0.0100), same
# formula. fal publishes no 2.6 output sizes, so 720p uses 2.5's page sizes (the largest for "auto"); 1080p and 4K stay
# unpriced (refused) until a staging job measures them. A video reference bills input + output seconds at another
# rate on both versions: reference-to-video refuses video_urls (caps.json guard).
SEEDANCE = ("seedance-25-i2v", "seedance-25-ref2v", "seedance-25-t2v", "seedance-26-i2v", "seedance-26-ref2v",
            "seedance-26-t2v")
SEEDANCE_USD_PER_1K_TOKENS = {"480p": 0.0214, "720p": 0.0214}
SEEDANCE_26_USD_PER_1K_TOKENS = {"720p": 0.0226}
SEEDANCE_SIZES = {
    "480p": {"21:9": (992, 432), "16:9": (864, 496), "4:3": (752, 560), "1:1": (640, 640), "3:4": (560, 752),
             "9:16": (496, 864)},
    "720p": {"21:9": (1470, 630), "16:9": (1280, 720), "4:3": (1112, 834), "1:1": (960, 960), "3:4": (834, 1112),
             "9:16": (720, 1280)},
}
# google/nano-banana-3 (/edit): "Input text and image tokens cost $1.764 per million tokens; output text and reasoning
# tokens cost $8.823 per million tokens; output image tokens cost $35.294 per million tokens." The bill is bounded from
# above (rule `token_bound`): input text at one token per UTF-8 byte + 64, each input image at 1,120 tokens (Gemini 3's
# default media resolution; staging edit: 1,125 input tokens for one image and a short prompt), a 1K output image at
# 1,120 tokens (staging and fal's sample), and 1,000 text/thinking tokens. fal-app sends thinking_level "minimal";
# staging used 236-243. No request parameter caps text/thinking tokens, so that allowance is NOT a proof: a job that
# thinks more than 1,000 tokens is billed above the bound (owner decision pending). At most 14 input images.
NANO_BANANA = {"nano-banana-3": [], "nano-banana-3-edit": ["image_urls", "mask_url"]}  # a mask is one more input image
NANO_RULE = {"kind": "token_bound", "text_params": ["prompt", "system_prompt"], "image_in_tokens": 1120,
             "max_images": 14, "out_image_tokens": {"param": "resolution", "tokens": {"1K": 1120}},
             "out_text_tokens": 1000, "usd_per_million": {"input": 1.764, "output_text": 8.823, "output_image": 35.294}}
NANO_MAX_TEXT_BYTES = 4 * 4000  # fal-app's guard: 4,000 characters in prompt and system_prompt, 4 bytes at most each


def _fal_billing(cap: str, rec: dict, fields: dict) -> None:
    """Make the record's cost fal's real bill (the tables above)."""
    rule, cost = rec["rule"], rec["cost"]
    if cap in HAPPYWAN:
        cost["offer"] = dict(HAPPYWAN_OFFER)
    if cap in COMBINE:
        rule["combine"] = dict(COMBINE[cap])
        rec["defaults"] = dict(sorted({**rec["defaults"], COMBINE[cap]["param"]: COMBINE[cap]["default"]}.items()))
    if cap in OUTPUT_PAD:
        rule["pad"], rec["pad_why"] = OUTPUT_PAD[cap]
    if cap in SOURCE_STARTED_SECONDS:
        rule["inputs_only"], rule["input_round"] = True, "ceil"
    if cap in WHOLE_SECONDS:
        rule["round"] = "ceil"
    if cap in LTX_FRAMES:
        fps = float(rule["fps"])
        per_pixel = round(fps / 1e6 * LTX_MP_USD, 16)
        rates = {}
        for value in fields["resolution"].get("enum") or []:
            dims = LTX_AUTO if value == "auto" else sv.IMAGE_SIZE_PRESETS[value]
            rates[value] = round(dims[0] * dims[1] * per_pixel, 10)
        bound = round(LTX_AUTO[0] * LTX_AUTO[1] * per_pixel, 10)
        rule["bills_frames"] = True
        rec["cost"] = {"tier": {"param": "resolution", "rates": rates, "custom": bound},
                       "grid": {"params": ["resolution"], "rates": rates, "custom": {"usd_per_pixel": per_pixel}},
                       "round_up_usd": LTX_MP_USD}
        rec["defaults"] = dict(sorted({**rec["defaults"], "resolution": fields["resolution"]["default"]}.items()))
        rec["basis"] = "provider_published (megapixel-frames, LPA-819 fal-billing eval)"
    if cap in SEEDANCE:
        grid, upper = {}, {}
        usd = SEEDANCE_26_USD_PER_1K_TOKENS if cap.startswith("seedance-26-") else SEEDANCE_USD_PER_1K_TOKENS
        for res, sizes in SEEDANCE_SIZES.items():
            if res not in usd:
                continue
            per = {ar: round(w * h * 24 / 1024 * usd[res] / 1000, 10)
                   for ar, (w, h) in sizes.items()}
            per["auto"] = max(per.values())
            grid[res], upper[res] = per, per["auto"]
        tier = cost["tier"]
        tier["rates"] = {k: upper[k] for k in tier["rates"]}
        cost["grid"] = {"params": ["resolution", "aspect_ratio"], "rates": {k: grid[k] for k in tier["rates"]}}
        rec["defaults"] = dict(sorted({**rec["defaults"],
                                       "aspect_ratio": fields["aspect_ratio"]["default"]}.items()))
        rec["basis"] = "provider_published (output tokens, LPA-819 fal-billing eval)"
    if cap in NANO_BANANA:
        rule = {**NANO_RULE, "image_params": NANO_BANANA[cap]}
        rec["rule"] = rule
        rec["cost"] = {"tier": {"param": "resolution", "rates": {"1K": 1.0}}}
        rule["default_num_images"] = 1
        rec["max_count"], rec["max_count_why"] = 1, "one image per call (fal-app's guard requires num_images 1)"
        biggest = {"prompt": "x" * NANO_MAX_TEXT_BYTES, "resolution": "1K"}
        if rule["image_params"]:
            biggest[rule["image_params"][0]] = ["x"] * rule["max_images"]
        rec["max"] = math.ceil(sv._token_bound(biggest, rule) * 1e6) / 1e6
        rec["max_why"] = ("the bound at 4,000 four-byte characters, every input image allowed and the 1K output "
                          "(USD: the quantity of a token_bound rule is its bill)")
        rec["unit"] = "usd_bound"
        rec["basis"] = "provider_published (tokens, bounded; LPA-819 fal-billing eval)"


# Largest quantity we allow where fal's schema sets none (in the model's unit). Each with its reason.
CHOSEN_MAX = {
    "ray-32-i2v": (5, "fal: \"10s is not available for image-to-video (start-frame requirement)\""),
    "happywan-prime-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "happywan-prime-i2v": (15, "one shot is 3-15 s (creative rule)"),
    "happywan-prime-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "muse-video-2-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "muse-video-2-i2v": (15, "one shot is 3-15 s (creative rule)"),
    "muse-video-2-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-v7-t2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-v7-i2v": (15, "one shot is 3-15 s (creative rule)"),
    "pixverse-v7-ref2v": (15, "one shot is 3-15 s (creative rule)"),
    "muse-video-2-v2v": (30, "a 15 s source and a 15 s output"),
    "muse-video-2-extend": (30, "a 15 s source and 15 s more"),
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
# fal's smallest num_frames (the `minimum` of num_frames in each endpoint's OpenAPI schema, read 2026-12-16; the
# committed schema copy keeps no minimums). The host-pay rule checks every frame count from here up: fal refuses fewer,
# and so do the cost function (rule `fal_min`: sdk-service refuses fewer before payment) and the published schema
# (`minimum`, so the Agent refuses fewer at plan time; LPA-819 v5 R2).
FRAMES_MIN = {
    "cosmos-3-i2v": 5,
    **{cap: 9 for cap in ("ltx-q-a2v", "ltx-q-a2v-lora", "ltx-q-extend", "ltx-q-hdr", "ltx-q-hdr-lora", "ltx-q-i2v",
                          "ltx-q-i2v-lora", "ltx-q-ingredient", "ltx-q-ref2v", "ltx-q-ref2v-lora", "ltx-q-t2v",
                          "ltx-q-t2v-lora")},
    "wan-22-i2v-lora": 17,
    "wan-22-t2v-lora": 17,
}
FRAMES_MAX_DEFAULT = (361 / 24, "one 15 s shot: 361 frames (24 x 15 + 1) at 24 fps, 15.04 s (30-day max 361 frames)")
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


def _is_auto(value) -> bool:
    return isinstance(value, str) and value.strip().lower() == "auto"


# LPA-819 v5, no `auto`: a request without a length is filled with the default, and "auto" has no cost (fal picks
# the length), so a default of "auto" is replaced. fal's schema states no concrete default for any of these
# models, so the default is the shortest common length, 5 s, where fal accepts it, else fal's shortest length.
AUTO_DEFAULT_SECONDS = 5.0


def _concrete_default(enum: list):
    """(fal's own enum value for the default length, why) for a duration whose schema default is "auto"."""
    lengths = [(sv._number(v), v) for v in enum if not _is_auto(v) and sv._number(v) is not None]
    if not lengths:
        raise Unverified("duration defaults to auto and fal's schema lists no length to use instead")
    five = [v for n, v in lengths if abs(n - AUTO_DEFAULT_SECONDS) <= sv.EPSILON]
    if five:
        return five[0], "fal's default is auto (no cost); 5 s, the shortest common length (LPA-819 v5)"
    n, v = min(lengths, key=lambda t: t[0])
    return v, f"fal's default is auto (no cost) and 5 s is not offered; {n:g} s, fal's shortest (LPA-819 v5)"


def _duration_rule(cap: str, fields: dict, row: dict):
    """(rule, max, why) for a model billed per second with a duration-like parameter, else None."""
    for param in ("duration", "append_duration"):
        if param in fields:
            break
    else:
        return None
    f = fields[param]
    rule = {"kind": "duration", "param": param}
    enum = f.get("enum")
    numbers = [sv._number(v) for v in enum or [] if sv._number(v) is not None]
    if "default" in f:
        rule["default"] = f["default"]
        if _is_auto(f["default"]):
            # fal_default: what fal renders when the parameter is absent (a host that does not inject defaults)
            rule["default"], rule["default_why"] = _concrete_default(enum or [])
            rule["fal_default"] = f["default"]
    if numbers:
        # "auto" lets fal pick the length: its size is unknown (sdk-service routes it to the largest payable app).
        # fal refuses any other length (unbilled), so the cost function refuses it too (LPA-819 v5 R2).
        if cap in CHOSEN_MAX:  # fal lists a length it does not serve for this endpoint (Ray 3.2 image-to-video: 10 s)
            limit, why = CHOSEN_MAX[cap]
            rule["fal_values"] = sorted(n for n in set(numbers) if n <= limit + sv.EPSILON)
            return rule, max(rule["fal_values"]), why
        rule["fal_values"] = sorted(set(numbers))
        return rule, max(numbers), "fal's largest duration"
    if cap not in CHOSEN_MAX:
        raise Unverified(f"{param} has no maximum in fal's schema and none is chosen here")
    typ, low = FAL_DURATION.get(cap, ("number", None))
    if typ == "integer" and low and low > 1:
        # fal refuses a shorter integer length (its OpenAPI `minimum`): so do the cost function (no price, no host
        # paid; 2026-12-17: a 1 s HappyWan or Muse job was priced at its own 1 s cost) and the published schema
        rule["fal_min"] = low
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
                if "fal_min" in found[0]:  # fal refuses a shorter output length: so does the cost function
                    rule["fal_min"] = found[0]["fal_min"]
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
            out["min_frames"] = FRAMES_MIN.get(cap, 1)
            if cap in FRAMES_MIN:
                rule["fal_min"] = FRAMES_MIN[cap]  # fal refuses fewer frames: so does the cost function (R2)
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
    if kind == "token_bound":
        return sorted({_token_bound_low(rule), limit})
    if kind in ("megapixels",) or rule.get("input_unit") == "megapixels":
        return [float(n) for n in range(1, int(limit) + 1)]
    step = 1 if limit <= 60 else 5 if limit <= 300 else 10 if limit <= 600 else 60
    values = [float(n) for n in range(step, int(limit) + 1, step)]
    if limit not in values:
        values.append(float(limit))
    low = [float(n) for n in range(1, step)]
    floor = rule.get("fal_min") if kind in ("duration", "sum") else None  # frames: fal_min counts frames, not seconds
    # fal refuses a length below its minimum (fal_min): no such job is offered, so none gets a rung (2026-12-17:
    # minimax-h3's 1 s and 3 s rungs, below fal's 5 s, were placed from this grid)
    return sorted(v for v in set(low + values) if floor is None or v >= float(floor) - sv.EPSILON)


def _token_bound_low(rule: dict) -> float:
    """The smallest bill of a token_bound rule: no text, no input image, at its cheapest output tier."""
    tier = rule["out_image_tokens"]
    return min(sv._token_bound({tier["param"]: value}, rule) for value in tier["tokens"])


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


# The host-pay rule (owner, LPA-819 v5, 2026-12-16; no exceptions since 2026-12-17): for every job size of an offered,
# size-priced model, fractional sizes included (fal bills fractional quantities), the cheapest app whose price covers
# the job is paid at most max(RULE_RATIO x its cost, its cost + RULE_SLACK_USD) (rule 1), and some app covers it
# (rule 2). The model's own apps and the SHARED apps (below) both count. The constants and the bound live in
# size_variants.py (sdk-service enforces the bound at routing with size_variants.covering_candidates).
# place_rungs.py placed the own rungs on whole sizes; check_rule (below) holds every model to the rule on continuous
# sizes and fails the build on any break.
RULE_RATIO = sv.RULE_RATIO
RULE_SLACK_USD = sv.RULE_SLACK_USD
rule_bound = sv.rule_bound

# The shared price-step backstop (LPA-819 design d2, owner 2026-12-17, decision "cent grid"): one model-agnostic ladder
# of apps storyboard/falpay-c<cents>, from SHARED_FIRST_USD up to MAX_APP_USD, each step the floor to the cent of
# max(RULE_RATIO x p, p + RULE_SLACK_USD). For any cost c in (0, MAX_APP_USD]: if c <= $0.02 the $0.02 app is within
# c + $0.02; if p(k) < c <= p(k+1), then p(k+1) <= max(1.25 p(k), p(k) + 0.02) < max(1.25 c, c + 0.02). So the shared
# ladder alone meets rule 1 at every size of every model. Any offered model may run on a shared app (the model comes
# from the payload's `capability` field; fal-app runs the same price guard with the shared app's price).
SHARED_FIRST_USD = 0.02


def shared_grid(first: float = SHARED_FIRST_USD, top: float = MAX_APP_USD) -> list[float]:
    """The shared ladder's prices, in whole cents, cheapest first: 29 apps, $0.02 ... $15."""
    cents = [int(round(first * 100))]
    while cents[-1] < int(round(top * 100)):
        p = cents[-1]
        nxt = max(math.floor(RULE_RATIO * p + 1e-9), p + int(round(RULE_SLACK_USD * 100)))  # floor to the cent
        cents.append(min(nxt, int(round(top * 100))))
    return [c / 100 for c in cents]


def shared_apps() -> list[dict]:
    """[{"name": "falpay-c2", "price": 0.02}, ...]: the shared apps, cheapest first."""
    return [{"name": sv.shared_name(p), "price": p} for p in shared_grid()]


# Rungs retired by the shared ladder (owner 2026-12-17, decision D6): no 30-day job is paid less with any of them once
# the shared ladder exists (at most one per model; ladder-design.md section 5). Retired here, not in rungs-v5.json, so
# every other app keeps its name (no LCC churn) and the total stays at MAX_APPS_PER_HOST.
RETIRED_WHY = "no 30-day job is paid less with it once the shared ladder exists (LPA-819 d2, owner 2026-12-17)"
RETIRED = (
    "gemini-tts--801c", "sonilo-t2m--158s", "happywan-edit--480p1s", "sonilo-v2m--4s",
    "h3-max-extend--480p1s", "veed-clean-audio--97s", "ltx-q-a2v--c4", "bria-video-bg-remove--1s",
    "heygen-translate-speed--2s", "heygen-twin--1s", "lipsync--1s", "talking-head--1s",
    "grok-imagine-lite-i2v--720p1s",
    "sync-lipsync-v3--1s", "grok-imagine-lite-t2v--480p2s",
    "veed-lipsync-v2--1s", "ltx-q-ref2v--c4",
)
# Rungs no real job can reach once the cost is fal's real bill (LPA-819 fal-billing eval, 2026-12-17): cosmos bills
# whole seconds, so its fractional-second rungs (priced between two whole-second costs) are never the cheapest
# covering app. Retired the same way: names kept reserved, not registered.
RETIRED_UNREACHABLE_WHY = ("placed at a 30-day job's cost recorded under the flat price; under the token bound even a "
                           "one-character 1K request costs more, so no job is paid by it (2026-12-17)")
RETIRED_UNREACHABLE = ("nano-banana-3--1k", "nano-banana-3-edit--1k")
RETIRED_REASONS = {**{n: RETIRED_WHY for n in RETIRED}, **{n: RETIRED_UNREACHABLE_WHY for n in RETIRED_UNREACHABLE}}
RETIRED = RETIRED + RETIRED_UNREACHABLE


def _rule_quantities(rec: dict) -> list[float]:
    """Every quantity a job can have, as fine as fal bills it (the rule holds for each job, not for a grid of them):
    each character (characters), each frame at the priced frame rate (frames), each whole second (duration with no
    enum, input and sum: every second, where _quantities steps by 5, 10 or 60 above a minute). Other kinds keep
    _quantities (fal's enum, whole tokens / megapixels / images)."""
    rule, limit = rec["rule"], float(rec["max"])
    kind = rule["kind"]
    if kind == "characters":
        return [n / 1000 for n in range(1, int(round(limit * 1000)) + 1)]
    if kind == "frames" and _number_or_none(rule.get("fps")):
        fps = float(rule["fps"])
        first = int(rec.get("min_frames", 1))
        return [n / fps for n in range(first, int(math.floor(limit * fps + sv.EPSILON)) + 1)]
    if rule.get("input_unit") == "megapixels":
        return _quantities(rec)
    if kind in ("input", "sum") or (kind == "duration" and not (rule.get("param") and rec.get("quantities"))):
        # a duration starts at fal's minimum (fal_min): fal refuses a shorter one, so the rule does not hold for it
        # (a sum bills the inputs too, so its total is above the output's minimum: starting there is safe)
        first = int(math.ceil(float(rule["fal_min"]))) if kind in ("duration", "sum") and rule.get("fal_min") else 1
        values = [float(n) for n in range(first, int(math.floor(limit + sv.EPSILON)) + 1)]
        return sorted(set(values) | {limit})
    return _quantities(rec)


def _number_or_none(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def rule_jobs(rec: dict) -> list[tuple[float, float, dict]]:
    """Every job size the rule checks, as (cost, quantity, args), cheapest first, one per distinct cost (the
    simplest job at it): every tier value (and a custom size) x every quantity a job can have (_rule_quantities) x
    every option set and item count the cost block prices, fal's defaults otherwise."""
    size = _size(rec)
    cost = rec["cost"]
    tier = cost.get("tier")
    values = [None] + (list(tier["rates"]) if tier else [])
    if tier and isinstance(tier.get("custom"), (int, float)):
        values.append(dict(CUSTOM_SIZE))
    options = cost.get("options") or []
    option_sets = list(itertools.product(*[[None, o["when"]] for o in options])) or [()]
    item = cost.get("per_item")
    items = range(0, int(item["max"]) + 1) if item else [None]
    out: dict[float, tuple[float, float, dict]] = {}
    for q, t, opts, n in itertools.product(_rule_quantities(rec), values, option_sets, items):
        args: dict = {}
        if t is not None:
            args[tier["param"]] = t
        for o, value in zip(options, opts):
            if value is not None:
                args[o["param"]] = value
        if n:
            args[item["param"]] = ["x"] * n
        if rec["rule"]["kind"] == "count":
            args["num_images"] = int(q)
        c, _, reason = sv.request_cost(size, args, quantity=q)
        if reason is not None:
            continue
        key = round(c, 9)
        if key not in out or (len(args), q) < (len(out[key][2]), out[key][1]):
            out[key] = (c, q, args)
    return sorted(out.values(), key=lambda j: (j[0], j[1]))


def rule_applies(cap: str, rec: dict) -> bool:
    """The whole-size rung placement (place_rungs.py) covers an offered model whose cost depends on the job's size
    (more than one job cost). check_rule holds EVERY offered model to the rule, with no exception."""
    return len(rule_jobs(rec)) > 1


def rule_misses(rec: dict, prices: list[float]) -> list[tuple[float, float, dict, float | None]]:
    """The job sizes whose cheapest covering app (among `prices`) breaks the rule: (cost, quantity, args, app price
    or None when no app covers it)."""
    ps = sorted(prices)
    out = []
    for c, q, args in rule_jobs(rec):
        covering = [p for p in ps if sv.covers(p, c)]
        if not covering or covering[0] > rule_bound(c) + 1e-9:
            out.append((c, q, args, covering[0] if covering else None))
    return out


def rule_worst(rec: dict, prices: list[float]) -> tuple[float, float | None, dict | None]:
    """(the worst ratio of the cheapest covering app's price to a job's cost, that job's quantity and args)."""
    ps = sorted(prices)
    worst = (0.0, None, None)
    for c, q, args in rule_jobs(rec):
        covering = [p for p in ps if sv.covers(p, c)]
        if c <= 0:
            continue
        r = covering[0] / c if covering else math.inf
        if r > worst[0] + 1e-12:
            worst = (r, q, args)
    return worst


# fal's accepted sizes for the continuous check (fal OpenAPI per endpoint, read 2026-12-16; ladder-design.md section 1):
# an enum-less duration parameter is fal's `integer` (whole seconds only) or `number` (fractional), from fal's minimum.
# A duration not listed here is treated as fractional from SMALLEST_SECONDS (the stricter reading).
FAL_DURATION = {
    **{c: ("integer", 1) for c in ("grok-imagine-lite-i2v", "grok-imagine-lite-t2v", "grok-imagine-video",
                                   "grok-imagine-video-ref2v", "grok-imagine-video-t2v", "pixverse-i2v",
                                   "pixverse-ref2v", "pixverse-t2v", "pixverse-transition", "sonilo-t2m")},
    **{c: ("integer", 2) for c in ("happywan-extend", "happywan-i2v", "happywan-ref2v", "happywan-t2v",
                                   "happywan-prime-i2v", "happywan-prime-ref2v", "happywan-prime-t2v")},
    # fal's OpenAPI `minimum` of duration, read 2026-12-17 (the committed schema copy keeps no minimums)
    **{c: ("integer", 3) for c in ("pixverse-v7-i2v", "pixverse-v7-ref2v", "pixverse-v7-t2v")},
    **{c: ("integer", 4) for c in ("muse-video-2-extend", "muse-video-2-i2v", "muse-video-2-ref2v",
                                   "muse-video-2-t2v", "muse-video-2-v2v")},
    **{c: ("integer", 3) for c in ("kling-45-i2v", "kling-45-t2v")},
    **{c: ("integer", 5) for c in ("minimax-h3-i2v", "minimax-h3-ref2v", "minimax-h3-t2v", "pixelcut-loop")},
    "h3-max-extend": ("number", 0.71), "h3-max-insert": ("number", 5), "minimax-music-3": ("number", 1),
    "mirelo-sfx": ("number", 0.1), "mirelo-sfx-extend": ("number", 1), "mirelo-sfx-v2v": ("number", 1),
    "sonilo-v2m": ("number", 1),
}
# The shortest input file (seconds) and image (megapixels), the fewest characters and tokens a job may have: costs
# from here up are checked (the shared ladder covers any cost from $0).
SMALLEST_SECONDS = 0.001
SMALLEST_MEGAPIXELS = 0.001
# The highest frames_per_second fal accepts on an offered frames model (ltx-q-*: 1-60, cosmos-3-i2v and wan-22-*-lora:
# 4-60): the cost function sizes frames at the caller's rate (owner D4), so num_frames / 60 is the shortest job.
MAX_CALLER_FPS = 60


def rule_contexts(rec: dict):
    """Every priced context of a model: each tier value (fal's default too, and a custom size) x option set x item
    count, as the arguments that select it."""
    cost = rec["cost"]
    tier = cost.get("tier")
    values = [None] + (list(tier["rates"]) if tier else [])
    if tier and isinstance(tier.get("custom"), (int, float)):
        values.append(dict(CUSTOM_SIZE))
    options = cost.get("options") or []
    option_sets = list(itertools.product(*[[None, o["when"]] for o in options])) or [()]
    item = cost.get("per_item")
    items = range(0, int(item["max"]) + 1) if item else [None]
    grid = cost.get("grid") or {}
    second = (grid.get("params") or [None, None])[1:] or [None]
    for t, opts, n in itertools.product(values, option_sets, items):
        if second[0] and t is not None:  # every value of the grid's second parameter (e.g. each aspect ratio)
            for v2 in (grid["rates"].get(t) or {}):
                yield {tier["param"]: t, second[0]: v2}
        args: dict = {}
        if t is not None:
            args[tier["param"]] = t
        for o, value in zip(options, opts):
            if value is not None:
                args[o["param"]] = value
        if n:
            args[item["param"]] = ["x"] * n
        yield args


def rule_domain(cap: str, rec: dict, args: dict) -> tuple:
    """The quantities a job of this context can have, as fal accepts and bills them: ("pts", [q, ...]) for discrete
    sizes, ("iv", lo, hi) for a continuous range (fractional seconds, characters, frames at any caller rate, input
    lengths). `hi` is our limit at the context's tier."""
    size = _size(rec)
    rule = rec["rule"]
    kind = rule["kind"]
    limit = float(sv.tier_limit(size, sv.inject_defaults(size, args)))
    seconds_inputs = bool(rule.get("inputs")) and rule.get("input_unit") == "seconds"
    if kind == "fixed":
        return ("pts", [1.0])
    if kind == "count":
        return ("pts", [float(n) for n in range(1, int(rec.get("max_count", 1)) + 1)])
    if kind == "megapixels":
        if not sv.ROUND_UP_MEGAPIXELS:
            return ("iv", SMALLEST_MEGAPIXELS, limit)
        count = int(rec.get("max_count", 1))
        return ("pts", sorted({float(mp * n) for mp in range(1, int(limit) + 1) for n in range(1, count + 1)
                               if mp * n <= limit + sv.EPSILON}))
    if kind == "input":
        return ("iv", SMALLEST_MEGAPIXELS if rule.get("input_unit") == "megapixels" else SMALLEST_SECONDS, limit)
    if kind == "sum":
        low = 2 * SMALLEST_SECONDS if rule.get("output_follows") else SMALLEST_SECONDS
        if rule.get("param"):
            low = FAL_DURATION.get(cap, ("number", SMALLEST_SECONDS))[1] + SMALLEST_SECONDS
        return ("iv", low, limit)
    if kind == "characters":
        return ("iv", 0.001, limit)
    if kind == "tokens":
        return ("iv", sv.TOKEN_TEMPLATE_OVERHEAD / 1000.0, limit)
    if kind == "token_bound":
        return ("iv", _token_bound_low(rule), limit)
    if kind == "frames":
        first = int(rec.get("min_frames", rule.get("fal_min") or 1))
        return ("iv", first / MAX_CALLER_FPS, limit)
    if kind == "duration":
        values = rule.get("fal_values") or rec.get("quantities")
        if seconds_inputs:
            return ("iv", float(min(values)) if values else SMALLEST_SECONDS, limit)
        if values:
            return ("pts", [float(v) for v in values if v <= limit + sv.EPSILON])
        typ, low = FAL_DURATION.get(cap, ("number", SMALLEST_SECONDS))
        if typ == "integer":
            return ("pts", [float(v) for v in range(int(low), int(math.floor(limit + sv.EPSILON)) + 1)])
        return ("iv", float(low), limit)
    raise SystemExit(f"{cap}: no continuous domain for rule kind {kind!r}")


def _rule_check(c: float, prices: list[float]):
    """None when a job costing `c` meets the rule on `prices` (sorted); else ("UNDER", c, None) when no app covers it
    (rule 2) or ("OVER", c, cheapest covering price) (rule 1)."""
    covering = [p for p in prices if sv.covers(p, c)]
    if not covering:
        return ("UNDER", c, None)
    if covering[0] > rule_bound(c) + 1e-9:
        return ("OVER", c, covering[0])
    return None


def rule_breaks(cap: str, rec: dict, prices: list[float]) -> list[tuple]:
    """Every break of the rule over the model's continuous sizes, exactly: (kind, cost, price, args). The cheapest
    covering app is a step function of the cost and the bound grows with it, so on a continuous cost range [c0, c1]
    the worst jobs are c0 itself and the jobs just above each price in [c0, c1); a discrete size is checked as is.
    The cost of a context is non-decreasing in the quantity (a rate x max(q, min_units) + fees), so the range is
    [cost(lo), cost(hi)]."""
    size = _size(rec)
    ps = sorted(prices)
    out = []
    for args in rule_contexts(rec):
        domain = rule_domain(cap, rec, args)
        if domain[0] == "pts":
            costs = []
            for q in domain[1]:
                c, _, reason = sv.request_cost(size, args, quantity=q)
                if reason is None:
                    costs.append(c)
        else:
            c0, _, r0 = sv.request_cost(size, args, quantity=domain[1])
            c1, _, r1 = sv.request_cost(size, args, quantity=domain[2])
            if r0 is not None or r1 is not None:
                if r0 != r1:
                    out.append(("UNPRICEABLE", None, None, args))
                continue
            costs = [c0, c1] + [p + 2 * sv.EPSILON for p in ps if c0 <= p < c1]
        for c in costs:
            miss = _rule_check(c, ps)
            if miss:
                out.append((*miss, args))
    return out


def check_rule(models: dict, recs: dict) -> None:
    """Fail the build when any offered model breaks the rule at any size (rule_breaks), on its own apps and the
    shared apps."""
    shared = shared_grid()
    broken = {}
    for cap in offered_caps(models, recs):
        rec = recs[cap]
        own = [float(rec["base"]["price"])] + [_job_cost(rec, a) for a in rec["apps"]]
        breaks = rule_breaks(cap, rec, own + shared)
        offer = rec["cost"].get("offer")
        if offer:  # and while fal's offer lasts (the apps keep their list prices)
            with sv.clock_at(float(offer["until_unix"]) - sv.OFFER_END_HORIZON_S - 1):  # the last admission at the offer
                breaks += [("OFFER", *b) for b in rule_breaks(cap, rec, own + shared)]
        if breaks:
            broken[cap] = breaks[:3]
    if broken:
        raise SystemExit(f"the host-pay rule breaks on {len(broken)} models: {broken}")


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


def active_app_count(models: dict, recs: dict) -> int:
    """The apps a fal host registers, counted as fal-app's with_variants and with_shared count them: one base app per
    active model (capacity not 0), one per rung of each active, priced model, and the shared apps."""
    n = 0
    for cap, entry in models["models"].items():
        if entry.get("capacity") == 0:
            continue
        n += 1 + len((recs.get(cap) or {}).get("apps") or [])
    if offered_caps(models, recs):
        n += len(shared_grid())
    return n


def _job_cost(rec: dict, app: dict) -> float:
    c, _, reason = sv.request_cost(_size(rec), dict(app["args"]), quantity=float(app["quantity"]))
    if reason:
        raise SystemExit(f"a rung cannot be priced ({reason}): {app}")
    return _price(c)


def records(models: dict, catalogue: dict, agent: dict, schema: dict, phase1: dict) -> tuple[dict, dict, dict]:
    """(priced records, unverified tier values, exceptions): each priced model's rule, cost, defaults and max (fitted
    to one payment), and its base price at the catalogue's smallest call, before its apps are placed."""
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
        _fal_billing(cap, rec, f)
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
        # main's base price, the catalogue's smallest call (owner, 2026-12-11). A catalogue price that is a cost
        # rounded DOWN to the micro-dollar (illusion-diffusion: $0.038095 for $0.0380952) is rounded up instead.
        smallest = min(j[0] for j in jobs)
        if catalogue_base < _price(smallest) and smallest <= catalogue_base + 1e-6:
            rec["base"] = {"rule": "catalogue smallest call, rounded up to the micro-dollar",
                           "price": _price(smallest), "catalogue_price": catalogue_base}
        else:
            rec["base"] = {"rule": "catalogue smallest call", "price": catalogue_base}
        rec["apps"] = []
        out_models[cap] = rec
    return out_models, unverified, exceptions


def offered_caps(models: dict, recs: dict) -> list[str]:
    """The models that must cover every allowed job: active (capacity not 0), priced, and offered."""
    return sorted(c for c in recs if models["models"][c].get("capacity") != 0 and c not in NOT_OFFERED)


def apply_rungs(models: dict, recs: dict, rungs: dict, phase1: dict) -> None:
    """Set each offered model's base price and variants from rungs-v5.json, checking every number against the cost
    function: a variant's price is its job's cost rounded up, and the top app covers the biggest allowed job."""
    placed = rungs["models"]
    offered = offered_caps(models, recs)
    names = {sv.variant_name(cap, v["label"]) for cap, row in placed.items() for v in row["variants"]}
    stale = sorted(set(RETIRED) - names)
    if stale:
        raise SystemExit(f"RETIRED names apps rungs-v5.json does not place: {stale}")
    missing = sorted(set(offered) - set(placed))
    if missing:
        raise SystemExit(f"rungs-v5.json places no apps for {missing}; run prices/place_rungs.py")
    extra = sorted(set(placed) - set(offered))
    if extra:
        raise SystemExit(f"rungs-v5.json places apps for models that are not offered and priced: {extra}")
    for cap in offered:
        rec, row = recs[cap], placed[cap]
        base = float(row["base"]["price"])
        if "job" in row["base"]:
            job = row["base"]["job"]
            if _job_cost(rec, job) != base:
                raise SystemExit(f"{cap}: the base price {base} is not its job's cost {_job_cost(rec, job)}")
        catalogue = rec["base"].get("catalogue_price", rec["base"]["price"])
        rec["base"] = {"rule": row["base"]["why"], "price": base,
                       **({"catalogue_price": catalogue} if base != catalogue else {})}
        apps = []
        for v in row["variants"]:
            if sv.variant_name(cap, v["label"]) in RETIRED:
                continue
            job = {"quantity": v["quantity"], "args": v["args"]}
            if _job_cost(rec, job) != float(v["price"]):
                raise SystemExit(f"{cap}--{v['label']}: price {v['price']} is not its job's cost {_job_cost(rec, job)}")
            if abs(float(v["price"]) - base) <= sv.EPSILON:
                raise SystemExit(f"{cap}--{v['label']}: at the base app's price")
            apps.append({"label": v["label"], "quantity": float(v["quantity"]), "args": v["args"],
                         **({"phase1_max": v["phase1_max"]} if "phase1_max" in v else {})})
        if len({a["label"] for a in apps}) != len(apps):
            raise SystemExit(f"{cap}: two variants share a label")
        rec["apps"] = apps
        top = max([base] + [float(v["price"]) for v in row["variants"]
                            if sv.variant_name(cap, v["label"]) not in RETIRED] + shared_grid())
        # The shared ladder (top MAX_APP_USD) covers any job its own apps do not (LPA-819 d2): a model's costs may rise
        # above its own top app (e.g. a resolution priced by its real output size) without a new rung.
        if not sv.covers(top, _biggest_job(rec)[0]):
            raise SystemExit(f"{cap}: no app covers its biggest allowed job (${_biggest_job(rec)[0]:.4f})")
        if cap in phase1.get("rules", {}) and any("phase1_max" in a for a in apps):
            # Main's phase-1 rule: its app names take only jobs main's check accepts, and accept all of them.
            rec["phase1_rule"] = phase1["rules"][cap]
    count = active_app_count(models, recs)
    if count > MAX_APPS_PER_HOST:
        raise SystemExit(f"{count} apps per host, above {MAX_APPS_PER_HOST}")


def build(models: dict, catalogue: dict, agent: dict, schema: dict, phase1: dict, rungs: dict) -> dict:
    """rates.json from the inputs, at the list rates (BUILD_CLOCK: after every dated offer)."""
    with sv.clock_at(BUILD_CLOCK):
        return _build(models, catalogue, agent, schema, phase1, rungs)


def _build(models: dict, catalogue: dict, agent: dict, schema: dict, phase1: dict, rungs: dict) -> dict:
    out_models, unverified, exceptions = records(models, catalogue, agent, schema, phase1)
    apply_rungs(models, out_models, rungs, phase1)
    check_rule(models, out_models)
    return {
        "_what": "The fal rate table the fleet prices its fal apps from (LPA-819 phase 2). Costs are fal's, "
        "WITHOUT the Agent's margin. Generated by build_rates.py; sync_prices.py turns it into models.json "
        "prices and size blocks. Never edit a number here by hand: change an input and rebuild.",
        "_inputs": {
            "catalogue": catalogue["_source"],
            "agent_tables": "prices/inputs/agent-tiers-and-pins.json",
            "fal_schema": schema["_source"],
            "rungs": "prices/inputs/rungs-v5.json",
        },
        "_policy": {
            "max_app_usd": MAX_APP_USD,
            "max_apps_per_host": MAX_APPS_PER_HOST,
            "apps_per_host": active_app_count(models, out_models),
            "not_offered": dict(sorted(NOT_OFFERED.items())),
            "placement": rungs.get("_placement", {}),
            "retired": dict(RETIRED_REASONS),
        },
        "shared": {
            "_what": "The shared price-step backstop (LPA-819 design d2, owner 2026-12-17): any offered model may run "
            "on these apps (storyboard/<name>), the model named in the payload's capability field. Each price is the "
            "floor to the cent of max(1.25 x the previous, the previous + $0.02), so the ladder alone meets the "
            "host-pay rule for every cost up to $15 (one payment).",
            "app_prefix": "storyboard/",
            "capability_field": sv.SHARED_CAPABILITY_FIELD,
            "rule": {"ratio": RULE_RATIO, "slack_usd": RULE_SLACK_USD},
            "apps": shared_apps(),
            "models": offered_caps(models, out_models),
        },
        "models": out_models,
        "unverified": dict(sorted(unverified.items())),
        "exceptions": dict(sorted(exceptions.items())),
    }


def load_schema() -> dict:
    import build_schemas  # noqa: PLC0415 (it imports size_variants too; loaded only when building)

    full = json.loads(SCHEMA.read_text())
    return {"caps": build_schemas.trimmed(full),
            "_source": {"path": "prices/inputs/fal-input-schemas.json", "source": full["source"]}}


def render(doc: dict) -> str:
    return json.dumps(doc, indent=1, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail instead of writing when rates.json differs")
    args = parser.parse_args(argv)
    load = lambda p: json.loads(p.read_text())  # noqa: E731
    want = render(build(load(MODELS), load(CATALOGUE), load(AGENT), load_schema(), load(PHASE1), load(RUNGS)))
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
