#!/usr/bin/env python3
"""Generate app definitions from the catalogs bundled in the build context."""

import argparse
from decimal import Decimal
import json
from pathlib import Path
import re

from daydream_schema import daydream_livepeer_spec, daydream_spec
from openapi_spec import fal_spec, tools_spec

DAYDREAM_PRICE = "0.1050"
DAYDREAM_PRICES = {
    "daydream": {"daydream/music": DAYDREAM_PRICE},
    "daydream-livepeer": {"daydream/livepeer": DAYDREAM_PRICE},
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    # Accept the former catalog switch for existing commands.
    parser.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    fal_models, tool_rows = load_catalogs(args.context)
    if not fal_models:
        parser.error("models.json must contain at least one enabled Fal model")
    config = json.loads((args.context / "app-config.json").read_text())
    registry = json.loads((args.context / "tool-registry.json").read_text())
    revision = json.loads((args.context / "source-manifest.json").read_text())["source_revision"]
    image = json.loads(args.images.read_text())["apps"]
    if not isinstance(image, str) or not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
        parser.error("images.json must provide an image pinned by SHA-256 in 'apps'")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        parser.error("source-manifest.json must provide a full commit SHA in 'source_revision'")

    release = f"https://github.com/livepeer/agent-apps/releases/download/main-{revision}"
    catalogs = {
        "fal": ({name: model.get("price", 0) for name, model in fal_models.items()}, fal_spec(fal_models)),
        "tools": (tool_rows, tools_spec(tool_rows, registry)),
        "daydream": (DAYDREAM_PRICES["daydream"], daydream_spec()),
        "daydream-livepeer": (DAYDREAM_PRICES["daydream-livepeer"], daydream_livepeer_spec()),
    }
    files = {}
    for kind, (prices, spec) in catalogs.items():
        spec_name = f"{kind}.openapi.json"
        files[f"{kind}.toml"] = definition(kind, prices, config[kind], image, f"{release}/{spec_name}")
        files[spec_name] = json.dumps(spec, indent=2, allow_nan=False) + "\n"
    args.output.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        output = args.output / name
        output.write_text(content, encoding="utf-8")
        print(f"{output}: {len(content.encode())} bytes")


def load_catalogs(context):
    return load_catalog_files(context / "models.json", context / "tools.json")


def load_catalog_files(models_path, tools_path):
    models = json.loads(Path(models_path).read_text(), parse_float=Decimal)["models"]
    tools = json.loads(Path(tools_path).read_text(), parse_float=Decimal)
    fal_models = {}
    for name, model in sorted(models.items()):
        # A definition needs a price for every app: a zero-capacity model, or one the catalogue does not price
        # (caps.json marks them `unpriced`; the fleet runs those off-chain at $0), is left out.
        if model.get("capacity") == 0 or not model.get("price"):
            continue
        app = f"storyboard/fal-{name}"
        fal_models[app] = model
        size = model.get("size") or {}
        for variant in size.get("variants") or []:
            rule = size.get("rule") or {}
            if (rule.get("kind") in ("input", "sum") or rule.get("inputs")) and "phase1_max" not in variant:
                # A new variant sized by an input file's length always fails on a managed host (fal-app cannot
                # measure inputs): not listed (fal_app.never_runs_on_lcc). Its route number stays reserved.
                continue
            # LPA-819 phase 2: a variant has no size limit of its own. The runner refuses a request whose fal cost
            # (prices/size_variants.request_cost) its price does not cover.
            fal_models[f"{app}--{variant['label']}"] = {"model_id": model["model_id"], "price": variant["price"]}
    for name, price in shared_apps(models_path, fal_models):
        fal_models[name] = {"shared": True, "price": price}
    tool_rows = {
        row["name"]: row.get("price_usd", 0)
        for row in tools
        if row.get("kind", "tool") == "tool"
    }
    return fal_models, tool_rows


def shared_apps(models_path, fal_models):
    """[(app id, price)] of the shared price-step apps (LPA-819 d2) the models.json "shared" block lists, when any of
    its models is listed here (fal_app.with_shared registers the same): a job names its model in `capability`."""
    shared = json.loads(Path(models_path).read_text(), parse_float=Decimal).get("shared") or {}
    if not any(f"storyboard/fal-{cap}" in fal_models for cap in shared.get("models") or []):
        return []
    prefix = shared.get("app_prefix", "storyboard/")
    return [(f"{prefix}{app['name']}", app["price"]) for app in shared.get("apps") or []]


def definition(kind, rows, config, image, openapi_url):
    quote = json.dumps
    capacity = config["capacity"]
    routes = config["routes"]
    if {route["name"] for route in routes} != rows.keys():
        raise ValueError(f"{kind} routes do not match the bundled catalog")
    lines = [f'name = "agent-{kind}"', "schema_version = 1", f"openapi_url = {quote(openapi_url)}"]
    for route in routes:
        name = route["name"]
        amount = Decimal(str(rows[name]))
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"{name}: expected a finite nonnegative USD price")
        lines.extend([
            "", "[[apps]]",
            f"name = {quote(name)}",
            f'path = {quote(route["path"])}',
            f"capacity = {capacity}",
            f'price = {{ amount = {quote(format(amount, "f"))}, currency = "usd", unit = "fixed" }}',
        ])
    lines.extend([
        "", "[container]", f"image = {quote(image)}", 'user = "10001:10001"',
        "", "[container.environment]", f"BACKEND_KIND = {quote(kind)}",
    ])
    if kind == "tools":
        lines.append('REGIONAL_BACKEND_TIMEOUT = "480"')
        lines.append(f'LIVEPEER_TOOL_SCRATCH_SLOTS = {quote(str(capacity))}')
    served = sorted(n[len("storyboard/fal-"):] for n in rows if n.startswith("storyboard/fal-") and "--" not in n)
    if kind == "fal" and served:
        # The models the shared price-step apps (storyboard/falpay-*) may run here. Removing a model's apps above?
        # Remove it here too, or the shared apps still run it.
        lines.append(f"LR_FAL_MODELS = {quote(','.join(served))}")
    secret_kind = "daydream" if kind in DAYDREAM_PRICES else kind
    secret_env = {"fal": "FAL_KEY", "daydream": "DAYDREAM_API_KEY"}.get(secret_kind)
    if secret_env:
        lines.extend([
            "", "[[container.secrets]]",
            f"name = {quote(secret_env)}",
            f'secret = "lp-app-{secret_kind}"',  # pragma: allowlist secret
            'key = "credential"',
        ])
    cpu, memory, scratch = ("2000m", "4096MiB", "640MiB") if kind == "tools" else ("500m", "512MiB", "128MiB")
    lines.extend([
        "", "[resources.limits]", f'cpu = "{cpu}"', f'memory = "{memory}"', 'ephemeral_storage = "128MiB"',
        "", "[http]", "port = 8080",
        "", "[health.readiness]", 'path = "/health"',
        "", "[filesystem]", 'shm_size = "16MiB"',
        "", "[[filesystem.scratch]]", 'path = "/tmp"', f'size = "{scratch}"',
        "", "[network]", 'egress = "public-https"',
        "", "[instances]", "replicas = 1", f"capacity_per_instance = {capacity}",
        "", "[runner]", 'mode = "persistent"',
    ])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
