"""Read model settings and pricing inputs from caps.json (LPA-855)."""

from __future__ import annotations

import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CAPS = ROOT / "caps.json"

OUTPUT_KINDS = ("image", "video", "audio", "3d", "text", "file")
STATUSES = ("active", "retired")
DISPLAY_REQUIRED = ("name", "provider")
DISPLAY_FIELDS = DISPLAY_REQUIRED + ("version",)

TABLES = (
    "tiers",
    "option_surcharges",
    "min_billed_units",
    "per_request_fees",
    "reference_surcharges",
    "resolution_pins",
    "tier_pins",
)


def problems(caps: dict) -> list[str]:
    """Every row that breaks the rules, as one line each."""
    out = []
    for cap, row in caps.items():
        where = f"caps.json: {cap}"
        fal = row.get("fal", {})
        if "model_id" not in fal:
            out.append(f"{where} has no fal.model_id")
        if {"price", "size"} & fal.keys():
            out.append(f"{where}: fal.price and fal.size are generated")
        if "cost" in row and "unpriced" in row:
            out.append(f"{where} has both cost and unpriced")
        if row.get("output_kind") not in OUTPUT_KINDS:
            out.append(f"{where}: output_kind must be one of {', '.join(OUTPUT_KINDS)}")
        if not isinstance(row.get("modality"), str) or not row["modality"]:
            out.append(f"{where}: modality must be a nonempty string")
        status, replacement = row.get("status"), row.get("replacement")
        if status not in STATUSES:
            out.append(f"{where}: status must be one of {', '.join(STATUSES)}")
        elif status == "retired" and "replacement" in row:
            target = caps.get(replacement) if isinstance(replacement, str) else None
            if target is None or target.get("status") != "active":
                out.append(f"{where} is retired: replacement must name an active cap")
            elif target.get("output_kind") != row.get("output_kind"):
                out.append(f"{where} is retired: its replacement {replacement} makes {target.get('output_kind')}, "
                           f"not {row.get('output_kind')}")
        elif replacement is not None:
            out.append(f"{where} is active: only a retired cap has a replacement")
        if "lora" in row and row["lora"] is not True:
            out.append(f"{where}: lora, when present, must be true")
        display = row.get("display")
        if display is not None or status == "active":
            if not isinstance(display, dict):
                out.append(f"{where} is active: give it a display block, e.g. "
                           '{"name": "Seedance 2.6 · Text to video", "provider": "ByteDance", "version": "2.6"}')
            else:
                missing = [k for k in DISPLAY_REQUIRED if not isinstance(display.get(k), str) or not display[k].strip()]
                extra = sorted(set(display) - set(DISPLAY_FIELDS))
                if missing:
                    out.append(f"{where}: display needs a nonempty {' and '.join(missing)}")
                if extra:
                    out.append(f"{where}: display has unknown fields {', '.join(extra)}")
                if "version" in display and (not isinstance(display["version"], str) or not display["version"].strip()):
                    out.append(f"{where}: display.version, when present, must be a nonempty string")
    return out


def split(doc: dict) -> tuple[dict, dict, dict]:
    """Model settings, provider catalogue, and tier and pin tables."""
    caps, headers = doc["caps"], doc["_headers"]
    errors = problems(caps)
    if errors:
        raise ValueError("\n".join(errors))
    models = {**headers["models"], "models": {}}
    for cap, row in caps.items():
        fal = dict(row["fal"])
        if row["status"] == "retired":
            fal["capacity"] = 0  # no runner registers it
        models["models"][cap] = fal
    catalogue = {
        **headers["catalogue"],
        "prices": {cap: row["cost"] for cap, row in caps.items() if "cost" in row},
        "unpriced": {cap: row["unpriced"] for cap, row in caps.items() if "unpriced" in row},
    }
    tiers = dict(headers["tiers"])
    for t in TABLES:
        tiers[t] = {cap: row[t] for cap, row in caps.items() if t in row}
    return models, catalogue, tiers


def load() -> tuple[dict, dict, dict]:
    return split(json.loads(CAPS.read_text()))


if __name__ == "__main__":
    raise SystemExit("Use python3 prices/sync_prices.py [--check] to build or check the pricing outputs.")
