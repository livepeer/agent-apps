#!/usr/bin/env python3
"""Build model_cards.json: one card per active cap, the facts prod's "new models" Discord thread posts.

    python prices/build_model_cards.py          # rewrite model_cards.json
    python prices/build_model_cards.py --check  # exit 1 if model_cards.json differs from caps.json + schemas.json

A card holds only facts this release already has: the `display` block of caps.json, what the cap makes, the
limits we sell (duration, resolutions, aspect ratios, ...), its reference inputs and its provider cost. It holds
no user price and no environment: simple-infra's prod promote adds those when it posts a card, from the markup
prod runs with. Run it after build_schemas.py and before build_manifest.py; the release lists it in MANIFEST.json.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CAPS = ROOT / "caps.json"
SCHEMAS = HERE / "schemas.json"
CARDS = HERE / "model_cards.json"
SCHEMA_ID = "livepeer.model-card/v1"

AUDIO_SWITCHES = ("generate_audio", "generate_audio_switch", "include_audio")


def _num(value):
    """A number from a schema value such as 5, "5" or "5s"; None when it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip().removesuffix("s")
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if number.is_integer() else number
    return None


def _clean(number):
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number


def _duration(row: dict, size: dict, props: dict) -> dict | None:
    """Seconds we sell: the priced range for per-second caps, else the schema's duration choices."""
    cost = row.get("cost", {})
    if cost.get("unit") == "second":
        out = {"min": _clean(cost.get("min_quantity")), "max": _clean(size.get("max")),
               "default": _clean(cost.get("default_quantity"))}
    else:
        field = props.get("duration")
        if not isinstance(field, dict):
            return None
        choices = [n for n in map(_num, field.get("enum") or []) if n is not None]
        out = {"min": min(choices) if choices else _num(field.get("minimum")),
               "max": max(choices) if choices else _num(field.get("maximum")),
               "default": _num(field.get("default"))}
    out = {k: v for k, v in out.items() if v is not None}
    return out or None


def _enum(props: dict, name: str) -> list | None:
    field = props.get(name)
    values = field.get("enum") if isinstance(field, dict) else None
    return list(values) if values else None


def _references(props: dict) -> list[dict]:
    """Every list input that takes media: its name, how many, and the fields of each item when they are objects."""
    out = []
    for name, field in sorted(props.items()):
        if not isinstance(field, dict) or field.get("type") != "array":
            continue
        items = field.get("items")
        is_object = isinstance(items, dict) and items.get("type") == "object"
        if not is_object and "url" not in name and "reference" not in name:
            continue
        if field.get("maxItems") == 0:  # listed by fal, refused by us
            continue
        ref: dict = {"field": name}
        if is_object:
            required = set(items.get("required") or [])
            ref["item_fields"] = [k + ("*" if k in required else "") for k in items.get("properties", {})]
        if isinstance(field.get("maxItems"), int):
            ref["max_items"] = field["maxItems"]
        out.append(ref)
    return out


def _cost(row: dict, size: dict) -> dict | None:
    cost = row.get("cost")
    if not cost or (cost.get("cost_basis") == "none" and "unit_usd" not in cost):
        return None
    tiers = (row.get("tiers") or {}).get("tiers") or {}
    offered = size.get("offered_tiers")
    # Tier names match case-insensitively (fal's 768P is the table's 768p); a card shows them as we sell them.
    by_name = {t.lower(): v for t, v in tiers.items()}
    if offered is None:
        per_unit = dict(tiers)
    else:
        per_unit = {t: by_name[str(t).lower()] for t in offered if str(t).lower() in by_name}
    if not per_unit:  # a table for custom sizes only, or no table: one price per unit
        per_unit = {"default": cost["unit_usd"]}
    # per_call_usd is the smallest job at the cost's own tier; at the cheapest tier we sell it costs that much less.
    min_job = cost["per_call_usd"]
    if tiers.get(cost.get("tier")) and "default" not in per_unit:
        min_job = round(min_job * min(per_unit.values()) / tiers[cost["tier"]], 6)
    return {"unit": cost["unit"], "usd_per_unit": per_unit, "min_job_usd": min_job}


def card(cap: str, row: dict, schema: dict, replaces: list[str]) -> dict:
    size = schema.get("size") or {}
    props = (schema.get("input_schema") or {}).get("properties") or {}
    kind = row["output_kind"]
    out: dict = {"id": cap, **row["display"], "kind": kind,
                 "fal_url": f"https://fal.ai/models/{row['fal']['model_id']}"}
    if kind in ("video", "audio"):
        duration = _duration(row, size, props)
        if duration:
            out["duration_s"] = duration
    if size.get("tier_param") == "resolution" and size.get("offered_tiers"):
        out["resolutions"] = list(size["offered_tiers"])
    elif _enum(props, "resolution"):
        out["resolutions"] = _enum(props, "resolution")
    for name, key in (("image_size", "image_sizes"), ("aspect_ratio", "aspect_ratios")):
        if _enum(props, name):
            out[key] = _enum(props, name)
    if kind == "video" and any(name in props for name in AUDIO_SWITCHES):
        out["audio"] = True
    if kind == "image" and isinstance(props.get("num_images"), dict):
        top = _num(props["num_images"].get("maximum")) or max(map(_num, props["num_images"].get("enum") or [0]))
        if top:
            out["max_images"] = top
    if kind in ("audio", "text"):
        for name in ("text", "prompt"):
            if isinstance(props.get(name), dict) and isinstance(props[name].get("maxLength"), int):
                out["max_chars"] = props[name]["maxLength"]
                break
        if _enum(props, "voice"):
            out["voices"] = len(_enum(props, "voice"))
    out["required_inputs"] = list((schema.get("input_schema") or {}).get("required") or [])
    out["references"] = _references(props)
    cost = _cost(row, size)
    if cost:
        out["cost"] = cost
    out["replaces"] = replaces
    return out


def build(caps: dict, schemas: dict) -> dict:
    replaces: dict[str, list[str]] = {}
    for cap, row in caps.items():
        if row.get("status") == "retired" and row.get("replacement"):
            replaces.setdefault(row["replacement"], []).append(cap)
    cards = {cap: card(cap, row, schemas.get(cap, {}), sorted(replaces.get(cap, [])))
             for cap, row in sorted(caps.items()) if row.get("status") == "active" and "cost" in row}
    return {"schema": SCHEMA_ID, "cards": cards}


def render(doc: dict) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if model_cards.json differs")
    args = parser.parse_args(argv)
    want = render(build(json.loads(CAPS.read_text())["caps"], json.loads(SCHEMAS.read_text())["caps"]))
    have = CARDS.read_text() if CARDS.exists() else ""
    if have == want:
        return 0
    if args.check:
        print("model_cards.json differs from caps.json and schemas.json; run prices/build_model_cards.py", file=sys.stderr)
        return 1
    CARDS.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
