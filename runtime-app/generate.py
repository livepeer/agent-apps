#!/usr/bin/env python3
"""Generate app definitions from the catalogs bundled in the build context."""

import argparse
from decimal import Decimal
import json
from pathlib import Path
import re


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    # Accept the former catalog switch for existing commands.
    parser.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    models = json.loads((args.context / "models.json").read_text(), parse_float=Decimal)["models"]
    tools = json.loads((args.context / "tools.json").read_text(), parse_float=Decimal)
    image = json.loads(args.images.read_text())["apps"]
    if not isinstance(image, str) or not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
        parser.error("images.json must provide an image pinned by SHA-256 in 'apps'")

    fal_rows = {
        f"storyboard/fal-{name}": model.get("price", 0)
        for name, model in sorted(models.items())
    }
    # fal-sized.toml: the same apps plus the size variants (LPA-819), each paid fal's cost of its largest request.
    variants = json.loads((args.context / "variants.json").read_text(), parse_float=Decimal)["variants"]
    sized_rows = dict(fal_rows)
    for cap, row in sorted(variants.items()):
        if cap in models:
            sized_rows.update({f"storyboard/fal-{v['name']}": v["price"] for v in row["variants"]})
    tool_rows = {
        row["name"]: row.get("price_usd", 0)
        for row in tools
        if row.get("kind", "tool") == "tool"
    }
    definitions = {
        "fal": definition("fal", fal_rows, image),
        "fal-sized": definition("fal", sized_rows, image),
        "tools": definition("tools", tool_rows, image),
    }
    args.output.mkdir(parents=True, exist_ok=True)
    for kind, content in definitions.items():
        output = args.output / f"{kind}.toml"
        output.write_text(content)
        print(f"{output}: {len(content.encode())} bytes")


def definition(kind, rows, image):
    quote = json.dumps
    lines = [f'name = "agent-{kind}"', "schema_version = 1"]
    for index, (name, price) in enumerate(rows.items()):
        amount = Decimal(str(price))
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"{name}: expected a finite nonnegative USD price")
        lines.extend([
            "", "[[apps]]",
            f"name = {quote(name)}",
            f'path = "/apps/o{index}"',
            "capacity = 2",
            f'price = {{ amount = {quote(format(amount, "f"))}, currency = "usd", unit = "fixed" }}',
        ])
    lines.extend([
        "", "[container]", f"image = {quote(image)}", 'user = "10001:10001"',
        "", "[container.environment]", f"BACKEND_KIND = {quote(kind)}",
    ])
    if kind == "fal":
        lines.extend([
            "", "[[container.secrets]]",
            'name = "FAL_KEY"',
            'secret = "lp-app-fal"',  # pragma: allowlist secret
            'key = "credential"',
        ])
    cpu, memory, scratch = ("500m", "512MiB", "128MiB") if kind == "fal" else ("1000m", "1536MiB", "512MiB")
    lines.extend([
        "", "[resources.limits]", f'cpu = "{cpu}"', f'memory = "{memory}"', 'ephemeral_storage = "128MiB"',
        "", "[http]", "port = 8080",
        "", "[health.readiness]", 'path = "/health"',
        "", "[filesystem]", 'shm_size = "16MiB"',
        "", "[[filesystem.scratch]]", 'path = "/tmp"', f'size = "{scratch}"',
        "", "[network]", 'egress = "public-https"',
        "", "[instances]", "replicas = 1", "capacity_per_instance = 2",
        "", "[runner]", 'mode = "persistent"',
    ])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
