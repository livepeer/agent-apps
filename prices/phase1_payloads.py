"""Test helper (not shipped): request payloads that probe main's phase-1 size check on every phase-1 app name
(LPA-819 phase 2, mixed-version rollout). Shared by fal-app and sdk-service tests; byte-identical copies."""

from __future__ import annotations

import itertools

DURATIONS = [None, "auto", 1, 2, 3, 4, "4s", 5, "5", "5s", 6, 7, 8, "8s", 9, 10, 12, 13, 14, 15, "15s", 16, 20, 30]
LENGTHS = [1, 120, 499, 500, 501, 999, 1000, 1001, 3999, 4000, 4999, 5000, 5001, 9000]
IMAGE_SIZES = [None, "square_hd", "square", "landscape_16_9", {"width": 2048, "height": 2048},
               {"width": 4096, "height": 4096}]
COUNTS = [None, 1, 2, 4]


def payloads(size: dict, tier_values: list) -> list[dict]:
    """Payloads for one sized model: its phase-1 rule's quantity grid x every tier value (and none)."""
    rule = size.get("phase1_rule") or size.get("rule") or {}
    kind = rule.get("kind")
    names = rule.get("param")
    name = (names[0] if isinstance(names, list) else names) or "duration"
    tier = rule.get("tier") or {}
    tiers = [None] + list(dict.fromkeys(list(tier.get("allowed") or []) + list(tier_values)))
    out: list[dict] = []
    if kind in ("duration", "frames"):
        grid = [{name: d} if d is not None else {} for d in DURATIONS]
        if kind == "frames":
            grid = [{name: f} for f in (None, 25, 97, 121, 161, 241, 361)]
            grid = [{} if g[name] is None else g for g in grid]
    elif kind == "characters":
        grid = [{name or "text": "x" * n} for n in LENGTHS]
    elif kind == "megapixels":
        grid = [{**({"image_size": s} if s is not None else {}), **({"num_images": c} if c else {})}
                for s, c in itertools.product(IMAGE_SIZES, COUNTS)]
    else:
        grid = [{}]
    for g, t in itertools.product(grid, tiers):
        p = {"prompt": "p", **g}
        if t is not None and tier.get("param"):
            p[tier["param"]] = t
        out.append(p)
    return out
