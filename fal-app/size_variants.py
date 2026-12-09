"""Size variants for fal apps whose provider cost depends on the request's size (LPA-819).

The network pays one fixed price per session, set before the request is seen. For an app
priced per second, character, token or megapixel, one price cannot match fal's bill for
every request. So such an app is also published as a few SIZE VARIANTS
(``storyboard/fal-<cap>--<label>``). Each variant has a maximum size, and its fixed price
is fal's cost of its LARGEST request. The runner refuses a request above its variant's
maximum before calling fal, and sdk-service routes each job to the smallest variant that
covers it. A host is then never paid less than fal bills for a job it accepts.

PURE: no network, no gateway imports. The SAME file is shipped in fal-app and
sdk-service, with the same generated variants.json (build_variants.py); test_size_variants.py
asserts the two copies are identical.

Rules (``size["rule"]``) work out a request's quantity in the app's catalogue unit:

    duration    a seconds parameter (8, 8.0, "8", "8s"); "auto" means the largest allowed
    frames      a frame-count parameter / fps
    characters  the length of a text parameter, in thousands of characters
    tokens      prompt (+ system prompt) length / CHARS_PER_TOKEN + max_tokens, in thousands
    megapixels  each image's megapixels (1024 x 1024 = 1), rounded UP to a whole megapixel as fal
                bills them, times num_images

A missing parameter uses the rule's ``default`` (the provider's schema default). A request
whose size cannot be worked out returns None: the caller treats it as unknown, never as 0.
"""

from __future__ import annotations

import math
from typing import Any

VARIANT_SEP = "--"

# Conservative: fewer characters per token means more tokens counted, so a prompt never
# counts below what the provider bills. Provider tokenizers average about 4 per token.
CHARS_PER_TOKEN = 3.0

# fal's preset image sizes (https://fal.ai/models/fal-ai/flux/dev/api, ImageSize enum).
IMAGE_SIZE_PRESETS = {
    "square_hd": (1024, 1024),
    "square": (512, 512),
    "portrait_4_3": (768, 1024),
    "portrait_16_9": (576, 1024),
    "landscape_4_3": (1024, 768),
    "landscape_16_9": (1024, 576),
}

# A quantity this close above a maximum still fits: float noise, not a bigger job.
EPSILON = 1e-9


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip().lower()
        if text.endswith("s"):
            text = text[:-1]
        try:
            n = float(text)
        except ValueError:
            return None
        return n if math.isfinite(n) else None
    return None


def _param(payload: dict, rule: dict) -> Any:
    names = rule.get("param")
    for name in names if isinstance(names, list) else [names]:
        if isinstance(name, str) and payload.get(name) is not None:
            return payload[name]
    return rule.get("default")


def _duration(payload: dict, rule: dict) -> float | None:
    raw = _param(payload, rule)
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return _number(rule.get("auto"))
    n = _number(raw)
    return n if n is not None and n > 0 else None


def _frames(payload: dict, rule: dict) -> float | None:
    frames = _number(_param(payload, rule))
    fps = _number(rule.get("fps"))
    if frames is None or frames <= 0 or not fps:
        return None
    return frames / fps


def _characters(payload: dict, rule: dict) -> float | None:
    text = _param(payload, rule)
    if not isinstance(text, str):
        # Dialogue TTS carries its words in turns[].text with no top-level text (as the Agent counts it).
        turns = payload.get("turns")
        if not isinstance(turns, list):
            return None
        parts = [
            t.get("text")
            for t in turns
            if isinstance(t, dict) and isinstance(t.get("text"), str)
        ]
        if not parts:
            return None
        text = "".join(parts)
    return len(text) / 1000.0


def _tokens(payload: dict, rule: dict) -> float | None:
    chars = 0
    for name in rule.get("text_params", ["prompt", "system_prompt"]):
        value = payload.get(name)
        if isinstance(value, str):
            chars += len(value)
    max_tokens = _number(payload.get("max_tokens"))
    if max_tokens is None:
        max_tokens = _number(rule.get("default_max_tokens"))
    if max_tokens is None or max_tokens <= 0:
        return None  # no output bound: the size is unknown
    return (math.ceil(chars / CHARS_PER_TOKEN) + max_tokens) / 1000.0


def _image_megapixels(size: Any) -> float | None:
    if isinstance(size, str):
        dims = IMAGE_SIZE_PRESETS.get(size)
    elif isinstance(size, dict):
        w, h = _number(size.get("width")), _number(size.get("height"))
        dims = (w, h) if w and h and w > 0 and h > 0 else None
    else:
        dims = None
    if not dims:
        return None
    return float(math.ceil(dims[0] * dims[1] / 1_048_576 - EPSILON))


def _megapixels(payload: dict, rule: dict) -> float | None:
    size = payload.get("image_size", rule.get("default_image_size"))
    if size is None and payload.get("width") is not None:
        size = {"width": payload.get("width"), "height": payload.get("height")}
    per_image = _image_megapixels(size)
    count = _number(payload.get("num_images", rule.get("default_num_images", 1)))
    if per_image is None or count is None or count < 1:
        return None
    return per_image * math.ceil(count)


_RULES = {
    "duration": _duration,
    "frames": _frames,
    "characters": _characters,
    "tokens": _tokens,
    "megapixels": _megapixels,
}


def tier_ok(rule: dict, payload: Any) -> bool:
    """A variant is priced at the catalogue's default tier. A request for a dearer tier (e.g. 4k) does not fit it."""
    tier = rule.get("tier") if isinstance(rule, dict) else None
    if not tier:
        return True
    value = (
        payload.get(tier["param"], tier.get("default"))
        if isinstance(payload, dict)
        else None
    )
    return isinstance(value, str) and value.strip().lower() in {
        v.lower() for v in tier["allowed"]
    }


def request_quantity(rule: dict, payload: Any) -> float | None:
    """The request's quantity in the app's catalogue unit, or None when it cannot be known."""
    if not isinstance(rule, dict) or not isinstance(payload, dict):
        return None
    fn = _RULES.get(rule.get("kind"))
    return fn(payload, rule) if fn else None


def fits(quantity: float | None, maximum: float) -> bool:
    return quantity is not None and quantity <= maximum + EPSILON


def variant_name(cap: str, label: str) -> str:
    return f"{cap}{VARIANT_SEP}{label}"


def label_for(rule_kind: str, maximum: float) -> str:
    """A short, stable label: 8s, 5000c (characters), 4kt (thousand tokens), 2mp. Never a dot: it is part of an app id."""
    if rule_kind in ("duration", "frames"):
        return f"{maximum:g}s".replace(".", "p")
    if rule_kind == "characters":
        return f"{round(maximum * 1000)}c"
    if rule_kind == "tokens":
        return f"{maximum:g}kt".replace(".", "p")
    return f"{maximum:g}mp".replace(".", "p")


def unit_cost(entry: dict) -> float:
    """Provider cost of one unit: the catalogue's display price without the Agent's margin, the cost basis
    catalogue-prices.json records (unit cost x default_quantity = default_per_call_usd)."""
    return entry["display_price_usd"] / (1 + entry["margin_pct"] / 100.0)


def cost_of(entry: dict, quantity: float) -> float:
    """fal's bill for a request of `quantity` units, rounded UP to a micro-dollar: per-unit cost x
    max(quantity, minimum billed) + the per-request fee."""
    billed = max(
        quantity, entry.get("min_quantity") or 0.0, entry.get("min_billed_units") or 0.0
    )
    total = unit_cost(entry) * billed + (entry.get("per_request_usd") or 0.0)
    return math.ceil(total * 1_000_000 - 1e-6) / 1_000_000


def check(row: dict, variant: dict, payload: Any) -> tuple[bool, float | None, str]:
    """Runner side: (fits, quantity, reason) for one request on one variant. Unknown size never fits."""
    rule = row.get("rule") or {}
    if not tier_ok(rule, payload):
        return (
            False,
            None,
            f"{rule['tier']['param']} must be one of {rule['tier']['allowed']} on this variant",
        )
    quantity = request_quantity(rule, payload)
    if quantity is None:
        return False, None, "the request size cannot be worked out"
    if not fits(quantity, variant["max"]):
        return (
            False,
            quantity,
            f"the request is {quantity:g} units, above this variant's {variant['max']:g}",
        )
    return True, quantity, ""


def pick(
    row: dict, payload: Any, offered: set[str] | None = None
) -> tuple[str | None, float | None]:
    """sdk-service side: (variant name, quantity) for one job, or (None, quantity) for the base capability.

    The base is used when the job fits the base's own price (quantity <= its minimum billed units), when its size or
    tier is unknown or dearer than the variants, when it is above every variant, or when no host offers a covering
    variant (`offered`: variant names some host advertises; None = don't filter). That is today's behaviour, so a
    variant never makes a job fail."""
    rule = row.get("rule") or {}
    if not tier_ok(rule, payload):
        return None, None
    quantity = request_quantity(rule, payload)
    if quantity is None or fits(quantity, row.get("base_max", 0.0)):
        return None, quantity
    for v in row.get("variants", []):
        if fits(quantity, v["max"]) and (offered is None or v["name"] in offered):
            return v["name"], quantity
    return None, quantity
