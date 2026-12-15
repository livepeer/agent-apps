#!/usr/bin/env python3
"""Add a fal capability: fetch its request schema from fal and write its caps.json row (LPA-855).

    python prices/add_cap.py happywan-i2v alibaba/happy-wan/image-to-video --output-kind video --modality i2v \\
        --unit second --unit-usd 0.10 --default-quantity 5
    python prices/add_cap.py some-cap fal-ai/some/endpoint --output-kind image --modality t2i --unpriced "no list price yet"
    python prices/add_cap.py happywan-i2v alibaba/happy-wan/image-to-video --refresh-schema   # schema only

Then run the generators (prices/caps.py, build_rates.py, sync_prices.py, build_schemas.py, build_manifest.py,
check_quotes.py --generate-sample) and open the PR; CI fails if any generated file is stale.

The schema comes from fal's public OpenAPI for the endpoint and is written to inputs/fal-input-schemas.json in the
shape the generators read (each field's enum, default, maxLength, array type, items and item counts). The price is
NEVER fetched: give the provider's LIST price per unit (not a launch discount), checked on fal's pricing page.
--unit-usd is a cost, without margin: the Agent adds AGENT_PRICE_MARKUP.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import caps  # noqa: E402

FAL_INPUT = HERE / "inputs" / "fal-input-schemas.json"
OPENAPI = "https://fal.ai/api/openapi/queue/openapi.json?endpoint_id={}"
UNITS = ("second", "image", "megapixel", "call", "1000_characters", "1000_tokens", "mesh", "track", "video",
         "audio_seconds")


def fetch_openapi(endpoint: str) -> dict:
    url = OPENAPI.format(urllib.parse.quote(endpoint, safe="/"))
    with urllib.request.urlopen(url, timeout=30) as res:  # noqa: S310 (fixed https host)
        return json.loads(res.read())


def _enum(prop: dict) -> list | None:
    values = prop.get("enum") or [v for alt in prop.get("anyOf") or [] for v in alt.get("enum") or []]
    return list(values) or None


def _array(prop: dict) -> dict | None:
    """The array branch of a field (itself, or its non-null anyOf alternative)."""
    if prop.get("type") == "array":
        return prop
    return next((alt for alt in prop.get("anyOf") or [] if alt.get("type") == "array"), None)


def _first(prop: dict, key: str):
    if key in prop:
        return prop[key]
    return next((alt[key] for alt in prop.get("anyOf") or [] if key in alt), None)


def prune(doc: dict, endpoint: str) -> dict:
    """fal's OpenAPI document cut to what the generators read, in inputs/fal-input-schemas.json's shape."""
    schemas = (doc.get("components") or {}).get("schemas") or {}
    named = [(n, b) for n, b in schemas.items() if n.endswith("Input") and len((b or {}).get("properties") or {}) > 1]
    pick = named[0] if named else next(((n, b) for n, b in schemas.items() if "prompt" in (b or {}).get("properties", {})), None)
    if pick is None:
        raise SystemExit(f"{endpoint}: fal's OpenAPI has no input schema")
    body = pick[1]
    fields = {}
    for name, prop in sorted((body.get("properties") or {}).items()):
        entry: dict = {}
        enum = _enum(prop)
        if enum:
            entry["enum"] = enum
        if "default" in prop:
            entry["default"] = prop["default"]
        if _first(prop, "maxLength") is not None:
            entry["maxLength"] = _first(prop, "maxLength")
        array = _array(prop)
        if array is not None:
            entry["type"] = "array"
            items = array.get("items") or {}
            entry["items"] = "object" if "$ref" in items else items.get("type", "object")
            for key in ("minItems", "maxItems"):
                if key in array:
                    entry[key] = array[key]
        fields[name] = entry
    return {"endpoint": endpoint, "required": sorted(body.get("required") or []), "fields": fields}


def add_schema(cap: str, schema: dict) -> None:
    doc = json.loads(FAL_INPUT.read_text())
    doc["caps"][cap] = schema
    doc["caps"] = dict(sorted(doc["caps"].items()))
    doc["capability_count"] = len(doc["caps"])
    FAL_INPUT.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


def row(args: argparse.Namespace) -> dict:
    out: dict = {"output_kind": args.output_kind, "modality": args.modality, "status": "active",
                 "fal": {"model_id": args.endpoint, "capacity": args.capacity}}
    if args.unpriced:
        out["unpriced"] = args.unpriced
        return out
    cost = {"per_call_usd": round(args.unit_usd * args.min_quantity, 10), "cost_basis": "provider_published",
            "unit_usd": args.unit_usd, "unit": args.unit, "min_quantity": args.min_quantity,
            "default_quantity": args.default_quantity,
            "default_per_call_usd": round(args.unit_usd * args.default_quantity, 10)}
    out["cost"] = cost
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cap", help="capability name, e.g. happywan-i2v (naming rule: <family>-<version>-<modality>)")
    parser.add_argument("endpoint", help="fal endpoint id, e.g. alibaba/happy-wan/image-to-video")
    parser.add_argument("--output-kind", choices=caps.OUTPUT_KINDS)
    parser.add_argument("--modality", help="t2i, t2v, i2v, edit, ref2v, extend, tts, ...")
    parser.add_argument("--capacity", type=int, default=1)
    parser.add_argument("--unit", choices=UNITS)
    parser.add_argument("--unit-usd", type=float, help="provider LIST cost per unit, without margin")
    parser.add_argument("--min-quantity", type=float, default=1)
    parser.add_argument("--default-quantity", type=float, default=1)
    parser.add_argument("--unpriced", help="reason the cap has no price yet (it is listed but never offered)")
    parser.add_argument("--refresh-schema", action="store_true", help="only refetch the schema of an existing cap")
    args = parser.parse_args(argv)

    doc = json.loads(caps.CAPS.read_text())
    exists = args.cap in doc["caps"]
    if args.refresh_schema:
        if not exists:
            parser.error(f"{args.cap} is not in caps.json")
    else:
        if exists:
            parser.error(f"{args.cap} is already in caps.json; edit its row, or pass --refresh-schema")
        if not args.output_kind or not args.modality:
            parser.error("--output-kind and --modality are required")
        if not args.unpriced and (args.unit is None or args.unit_usd is None):
            parser.error("give --unit and --unit-usd (the list price), or --unpriced <reason>")

    add_schema(args.cap, prune(fetch_openapi(args.endpoint), args.endpoint))
    if not args.refresh_schema:
        doc["caps"][args.cap] = row(args)
        errors = caps.problems(doc["caps"])
        if errors:
            raise SystemExit("\n".join(errors))
        caps.CAPS.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"{args.cap}: wrote {'the schema' if args.refresh_schema else 'its caps.json row and schema'}; "
          "now run the generators (see this script's help)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
