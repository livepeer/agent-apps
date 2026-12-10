"""Size variants for fal apps whose provider cost depends on the request's size (LPA-819).

The network pays one fixed price per session, set before the request is seen. For an app
priced per second, character, token or megapixel, one price cannot match fal's bill for
every request. So such an app is also published as a few SIZE VARIANTS
(``storyboard/fal-<cap>--<label>``, e.g. ``--8s``, ``--5000c``, ``--4kt``, ``--2mp``). Each variant has a maximum size, and its fixed price
is fal's cost of its LARGEST request. The runner refuses a request above its variant's
maximum before calling fal. A host is then never paid less than fal bills for a job it accepts.

A model's variants live in its models.json entry, under ``size``:

    "size": {"rule": {...}, "base_max": 2.0, "variants": [{"label": "5s", "max": 5, "price": 0.35}, ...]}

PURE: no network, no gateway imports.

Rules (``size["rule"]``) work out a request's quantity in the model's price unit, from the
fal arguments the runner will send:

    duration    a seconds parameter (8, 8.0, "8", "8s"); "auto" means the largest allowed
    frames      a frame-count parameter / fps
    characters  the length of a text parameter, in thousands of characters
    tokens      an upper bound on input tokens (UTF-8 bytes + template overhead) + max_tokens, in thousands
    megapixels  each image's megapixels (1024 x 1024 = 1), rounded UP to a whole megapixel as fal
                bills them, times num_images

A missing parameter uses the rule's ``default`` (the provider's schema default). A request
whose size cannot be worked out returns None: the caller treats it as unknown, never as 0.
"""

from __future__ import annotations

import math
from typing import Any

VARIANT_SEP = "--"

# An UPPER bound on input tokens, not an average. Byte-level BPE and SentencePiece with byte
# fallback emit at most one token per UTF-8 byte, so CJK or emoji text cannot count below its
# bill. The overhead covers the chat template (BOS/EOS, role headers).
TOKEN_TEMPLATE_OVERHEAD = 64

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
        try:
            n = float(value)  # a JSON integer too big for a float (e.g. 10**400) is unknown, not an error
        except OverflowError:
            return None
        return n if math.isfinite(n) else None
    if isinstance(value, str):
        text = value.strip().lower()
        text = text.removesuffix("s")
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
    # Media (images, audio, video) adds tokens the request cannot bound: unknown.
    if any(v for k, v in payload.items() if k.endswith(("_url", "_urls"))):
        return None
    tokens = TOKEN_TEMPLATE_OVERHEAD
    for name in rule.get("text_params", ["prompt", "system_prompt"]):
        value = payload.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            return None
        tokens += len(value.encode("utf-8"))
    if payload.get("max_tokens") is not None:
        max_tokens = _number(payload["max_tokens"])  # fal gets this value as sent: unreadable means unknown
    else:
        max_tokens = _number(rule.get("default_max_tokens"))
    if max_tokens is None or max_tokens <= 0:
        return None  # no output bound: the size is unknown
    return (tokens + max_tokens) / 1000.0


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
    megapixels = dims[0] * dims[1] / 1_048_576
    if not math.isfinite(megapixels):
        return None
    return float(math.ceil(megapixels - EPSILON))


def _megapixels(payload: dict, rule: dict) -> float | None:
    # What fal receives decides the size: image_size, else explicit width/height, and only then the default.
    if payload.get("image_size") is not None:
        size = payload["image_size"]
    elif payload.get("width") is not None or payload.get("height") is not None:
        size = {"width": payload.get("width"), "height": payload.get("height")}
    else:
        size = rule.get("default_image_size")
    per_image = _image_megapixels(size)
    count = _number(payload.get("num_images", rule.get("default_num_images", 1)))
    if per_image is None or count is None or count < 1:
        return None
    total = per_image * math.ceil(count)
    return total if math.isfinite(total) else None


_RULES = {
    "duration": _duration,
    "frames": _frames,
    "characters": _characters,
    "tokens": _tokens,
    "megapixels": _megapixels,
}
RULE_KINDS = frozenset(_RULES)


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


def variants_of(cap: str, entry: dict) -> list[dict]:
    """The variants a models.json entry declares, each with its app name (``<cap>--<label>``), smallest first."""
    size = entry.get("size") or {}
    return [
        {"name": variant_name(cap, v["label"]), "max": float(v["max"]), "price": v["price"]}
        for v in sorted(size.get("variants") or [], key=lambda v: float(v["max"]))
    ]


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
