#!/usr/bin/env python3
"""Add a fal capability: fetch its request schema from fal and write its caps.json row (LPA-855).

    python prices/add_cap.py happywan-i2v alibaba/happy-wan/image-to-video --output-kind video --modality i2v \\
        --unit second --unit-usd 0.10 --default-quantity 5
    python prices/add_cap.py some-cap fal-ai/some/endpoint --output-kind image --modality t2i --unpriced "no list price yet"
    python prices/add_cap.py happywan-i2v alibaba/happy-wan/image-to-video --refresh-schema   # schema only
    python prices/add_cap.py --refresh-object-items   # every array of objects: refetch its item fields from fal

For a new priced capability, place its rungs with prices/place_rungs.py and 30 days of job history.
Then run these commands from the repository root.

    python3 prices/sync_prices.py
    python3 prices/build_schemas.py
    python3 prices/build_model_cards.py
    python3 prices/build_manifest.py
    python3 runtime-app/route-table/route_table.py
    python3 prices/check_quotes.py --offline

The schema comes from fal's public OpenAPI for the endpoint and is written to inputs/fal-input-schemas.json in the
shape the generators read (each field's enum, default, maxLength, array type, items and item counts). The price is
NEVER fetched: give the provider's LIST price per unit (not a launch discount), checked on fal's pricing page.
--unit-usd is a cost, without margin: the Agent adds AGENT_PRICE_MARKUP.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import caps  # noqa: E402

FAL_INPUT = HERE / "inputs" / "fal-input-schemas.json"
OPENAPI = "https://fal.ai/api/openapi/queue/openapi.json?endpoint_id={}"
# Units whose job size varies (quantity of seconds, megapixels, characters or tokens): a cap billed in one needs the
# smallest job's quantity to set its base price.
PER_UNIT = ("second", "audio_seconds", "megapixel", "1000_characters", "1000_tokens")
DURATION_PARAMS = ("duration", "append_duration")  # the parameters build_rates.py reads a length from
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


def _request_body(doc: dict, schemas: dict) -> tuple[str, dict] | None:
    """The schema a POST's requestBody names by $ref (fal's queue endpoint takes its input there), or None."""
    for methods in (doc.get("paths") or {}).values():
        ref = ((((methods or {}).get("post") or {}).get("requestBody") or {}).get("content") or {}) \
            .get("application/json", {}).get("schema", {}).get("$ref")
        name = ref.rsplit("/", 1)[-1] if isinstance(ref, str) else None
        if name in schemas and (schemas[name] or {}).get("properties"):
            return name, schemas[name]
    return None


ITEM_DESCRIPTION_MAX = 200  # an item field's description, cut: enough for a planner to fill it (e.g. "@ref_name")


def item_schema(items: dict, schemas: dict):
    """An array's item type: a scalar's type name, or, for an object fal names by $ref, its fields (type, enum,
    a short description) and the ones it requires. Without the fields a planner can only guess the object's shape
    (pixverse-v7-ref2v image_references takes {image_url, ref_name}; plain URLs are refused by fal with a 422)."""
    ref = items.get("$ref")
    if not isinstance(ref, str):
        return items.get("type", "object")
    body = schemas.get(ref.rsplit("/", 1)[-1]) or {}
    props = {}
    for name, prop in sorted((body.get("properties") or {}).items()):
        field: dict = {}
        kind = _first(prop, "type")
        if kind == "null":
            kind = next((alt.get("type") for alt in prop.get("anyOf") or [] if alt.get("type") not in (None, "null")),
                        None)
        if "$ref" in prop or any("$ref" in alt for alt in prop.get("anyOf") or []):
            kind = "object"
        if kind:
            field["type"] = kind
        if kind == "array":  # strict JSON Schema consumers need every array's items
            inner = (_array(prop) or {}).get("items") or {}
            field["items"] = {"type": "object" if "$ref" in inner else inner.get("type", "string")}
        enum = _enum(prop)
        if enum:
            field["enum"] = enum
        if "default" in prop:
            field["default"] = prop["default"]
        text = " ".join(str(prop.get("description") or "").split())
        if text:
            field["description"] = text if len(text) <= ITEM_DESCRIPTION_MAX else text[:ITEM_DESCRIPTION_MAX - 1] + "…"
        props[name] = field
    if not props:
        return "object"
    out: dict = {"type": "object", "properties": props}
    if body.get("required"):
        out["required"] = sorted(body["required"])
    return out


def refresh_object_items() -> list[str]:
    """Refetch, from fal, the item schema of every array field whose items are recorded as a bare "object", and
    write only those items (no other field changes). Returns the "cap.field" names written."""
    doc = json.loads(FAL_INPUT.read_text())
    written = []
    for cap, schema in doc["caps"].items():
        bare = [f for f, v in schema["fields"].items() if isinstance(v, dict) and v.get("items") == "object"]
        if not bare:
            continue
        fresh = prune(fetch_openapi(schema["endpoint"]), schema["endpoint"])["fields"]
        for field in bare:
            items = (fresh.get(field) or {}).get("items")
            if isinstance(items, dict):
                schema["fields"][field]["items"] = items
                written.append(f"{cap}.{field}")
    FAL_INPUT.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return written


def prune(doc: dict, endpoint: str) -> dict:
    """fal's OpenAPI document cut to what the generators read, in inputs/fal-input-schemas.json's shape."""
    schemas = (doc.get("components") or {}).get("schemas") or {}
    named = [(n, b) for n, b in schemas.items() if n.endswith("Input") and len((b or {}).get("properties") or {}) > 1]
    pick = _request_body(doc, schemas) or (named[0] if named else None)
    if pick is None:
        pick = next(((n, b) for n, b in schemas.items() if "prompt" in (b or {}).get("properties", {})), None)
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
            entry["items"] = item_schema(array.get("items") or {}, schemas)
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


def _number(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def duration_choices(schema: dict) -> tuple[str, list[float]] | None:
    """(parameter, its numeric enum values) for the schema's duration parameter, when it lists numbers."""
    fields = schema.get("fields") or {}
    for param in DURATION_PARAMS:
        if param in fields:
            numbers = sorted(n for v in fields[param].get("enum") or [] if (n := _number(v)) is not None)
            return (param, numbers) if numbers else None
    return None


def resolve_quantities(args: argparse.Namespace, schema: dict) -> list[str]:
    """Fill args.min_quantity, args.default_quantity and args.min_request for a priced cap; return what is wrong."""
    unit, errors = args.unit, []
    choices = duration_choices(schema) if unit in ("second", "audio_seconds") else None
    args.min_request = None
    if args.min_quantity is None:
        if choices:
            args.min_quantity = choices[1][0]  # the smallest real job: fal's smallest duration choice
            args.min_request = {choices[0]: args.min_quantity}
        elif unit in PER_UNIT:
            errors.append(f"--min-quantity is required for a cap billed per {unit}: the quantity of the smallest "
                          f"job fal accepts, in {unit} units (the schema lists no duration choices to read it from)")
        else:
            args.min_quantity = 1
    if args.default_quantity is None:
        default = ((schema.get("fields") or {}).get(choices[0] if choices else "", {}) or {}).get("default")
        args.default_quantity = _number(default) if _number(default) is not None else args.min_quantity
    if choices and args.min_quantity < choices[1][0]:
        errors.append(f"--min-quantity {args.min_quantity:g} is below the smallest {choices[0]} fal accepts "
                      f"({choices[1][0]:g}): the base price would be too low; use {choices[1][0]:g} or more, "
                      "or leave --min-quantity out to read it from the schema")
    if errors:
        return errors
    if args.default_quantity < args.min_quantity:
        errors.append(f"--default-quantity {args.default_quantity:g} is below --min-quantity {args.min_quantity:g}")
    return errors


def row(args: argparse.Namespace) -> dict:
    display = {"name": args.name, "provider": args.provider}
    if args.version:
        display["version"] = args.version
    out: dict = {"display": display, "output_kind": args.output_kind, "modality": args.modality, "status": "active",
                 "fal": {"model_id": args.endpoint, "capacity": args.capacity}}
    if args.unpriced:
        out["unpriced"] = args.unpriced
        return out
    cost = {"per_call_usd": round(args.unit_usd * args.min_quantity, 10), "cost_basis": "provider_published",
            "unit_usd": args.unit_usd, "unit": args.unit, "min_quantity": args.min_quantity}
    if getattr(args, "min_request", None):
        cost["min_request"] = args.min_request
    cost.update(default_quantity=args.default_quantity,
                default_per_call_usd=round(args.unit_usd * args.default_quantity, 10))
    out["cost"] = cost
    return out


def check_args(parser: argparse.ArgumentParser, args: argparse.Namespace, doc: dict) -> None:
    """Every refusal that needs no network, before anything is fetched or written."""
    exists = args.cap in doc["caps"]
    if args.refresh_schema:
        if not exists:
            parser.error(f"{args.cap} is not in caps.json")
        have = doc["caps"][args.cap]["fal"].get("model_id")
        if args.endpoint != have:
            parser.error(f"{args.cap} runs on {have}, not {args.endpoint}: --refresh-schema refetches that endpoint's "
                         "schema; to change the endpoint, edit fal.model_id in caps.json first")
        return
    if exists:
        parser.error(f"{args.cap} is already in caps.json; edit its row, or pass --refresh-schema")
    if not args.output_kind or not args.modality:
        parser.error("--output-kind and --modality are required")
    if not args.name or not args.provider:
        parser.error('--name and --provider are required: how the model is announced, e.g. '
                     '--name "Seedance 2.6 · Text to video" --provider ByteDance --version 2.6')
    other = next((c for c, r in doc["caps"].items() if r["fal"].get("model_id") == args.endpoint), None)
    if other:
        parser.error(f"fal endpoint {args.endpoint} is already used by {other}; one endpoint is one cap")
    if args.unpriced:
        if args.unit_usd is not None or args.unit is not None:
            parser.error("--unpriced and --unit/--unit-usd contradict each other: a cap has a price or a reason, not both")
        return
    if args.unit is None or args.unit_usd is None:
        parser.error("give --unit and --unit-usd (the list price), or --unpriced <reason>")
    for name, value in (("--unit-usd", args.unit_usd), ("--min-quantity", args.min_quantity),
                        ("--default-quantity", args.default_quantity)):
        if value is not None and (not math.isfinite(value) or value <= 0):
            parser.error(f"{name} must be a finite number above 0, not {value}")


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ["--refresh-object-items"]:
        written = refresh_object_items()
        print(f"wrote the item schema of {len(written)} fields: {', '.join(written)}")
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cap", help="capability name, e.g. happywan-i2v (naming rule: <family>-<version>-<modality>)")
    parser.add_argument("endpoint", help="fal endpoint id, e.g. alibaba/happy-wan/image-to-video")
    parser.add_argument("--output-kind", choices=caps.OUTPUT_KINDS)
    parser.add_argument("--modality", help="t2i, t2v, i2v, edit, ref2v, extend, tts, ...")
    parser.add_argument("--name", help='display name with version and task, e.g. "Seedance 2.6 · Text to video"')
    parser.add_argument("--provider", help="who makes the model, e.g. ByteDance")
    parser.add_argument("--version", help="the model's version, e.g. 2.6 (leave out when it has none)")
    parser.add_argument("--capacity", type=int, default=1)
    parser.add_argument("--unit", choices=UNITS)
    parser.add_argument("--unit-usd", type=float, help="provider LIST cost per unit, without margin")
    parser.add_argument("--min-quantity", type=float, default=None,
                        help="the smallest job's quantity in --unit; read from the schema's smallest duration choice "
                             "when it lists one, else required for a per-unit cap (1 for a per-call cap)")
    parser.add_argument("--default-quantity", type=float, default=None,
                        help="the default job's quantity; the schema's default duration, else --min-quantity")
    parser.add_argument("--unpriced", help="reason the cap has no price yet (it is listed but never offered)")
    parser.add_argument("--refresh-schema", action="store_true", help="only refetch the schema of an existing cap")
    args = parser.parse_args(argv)

    doc = json.loads(caps.CAPS.read_text())
    check_args(parser, args, doc)
    schema = prune(fetch_openapi(args.endpoint), args.endpoint)
    if not args.refresh_schema:
        if not args.unpriced:
            errors = resolve_quantities(args, schema)
            if errors:
                parser.error("\n".join(errors))
        doc["caps"][args.cap] = row(args)
        errors = caps.problems(doc["caps"])
        if errors:
            parser.error("\n".join(errors))
    # Everything is valid: only now is anything written.
    add_schema(args.cap, schema)
    if not args.refresh_schema:
        caps.CAPS.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print(f"{args.cap}: wrote {'the schema' if args.refresh_schema else 'its caps.json row and schema'}; "
          "now run the generators, prices/place_rungs.py first (see this script's help)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
