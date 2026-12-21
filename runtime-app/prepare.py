#!/usr/bin/env python3
"""Assemble the managed image context from the agent-apps checkout."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

from generate import DAYDREAM_PRICES, load_catalogs

sys.path.insert(0, str(Path(__file__).resolve().parent / "route-table"))
import route_table  # noqa: E402


def app_config(context):
    """Each kind's capacity and routes. A route number comes from route-table/routes.json (stable: an app keeps
    its number, a new app is appended), so the same app is served at the same /apps/oN across releases."""
    fal, tools = load_catalogs(context)
    table = route_table.load()
    return {
        kind: {
            "capacity": capacity,
            "routes": route_table.routes_for(table, kind, list(apps)),
        }
        for kind, apps, capacity in (
            ("fal", fal, 2), ("tools", tools, 2),
            *((kind, prices, 1) for kind, prices in DAYDREAM_PRICES.items()),
        )
    }


def main():
    runtime = Path(__file__).resolve().parent
    repo = runtime.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--tools", type=Path, default=repo / "tool-app/capabilities.ffmpeg.json",
        help="Capability catalog to embed and use for generated definitions",
    )
    args = parser.parse_args()

    files = {
        name: runtime / name
        for name in ("entry.py", "daydream.py", "daydream_schema.py", "worker.py", "supervise.py", "Dockerfile")
    }
    files.update({
        "fal_app.py": repo / "fal-app/app.py",
        "models.json": repo / "fal-app/models.json",
        "lcc-main-sizes.json": repo / "fal-app/lcc-main-sizes.json",
        # The cost function lives in prices/ (LPA-850); size_variants imports size_phase1 for phase-1 names.
        "size_variants.py": repo / "prices/size_variants.py",
        "size_phase1.py": repo / "prices/size_phase1.py",
        # The price guard's input-length reader and its SSRF guard (LPA-819 S37): fal_app imports them.
        "media_probe.py": repo / "fal-app/media_probe.py",
        "net_guard.py": repo / "fal-app/net_guard.py",
        "tools.json": args.tools,
    })
    for dest, package, source_dir in (
        ("live-runner", repo / "live-runner", "."),
        ("tool-sdk", repo / "tool-ffmpeg/tool-sdk", "src/livepeer_tool_sdk"),
        ("tool-adapter", repo / "tool-app", "src/livepeer_tool_adapter"),
        ("tool-ffmpeg", repo / "tool-ffmpeg", "src/livepeer_tool_ffmpeg"),
    ):
        for name in ("pyproject.toml", "README.md"):
            files[f"{dest}/{name}"] = package / name
        modules = sorted((package / source_dir).glob("*.py"))
        if not modules:
            raise ValueError(f"No Python modules found in {package / source_dir}")
        for file in modules:
            files[f"{dest}/{file.relative_to(package).as_posix()}"] = file

    revision = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    for source in files.values():
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"Expected a regular source file at {source}")

    args.output.mkdir(parents=True)
    manifest = {"source_revision": revision}
    for name, source in files.items():
        dest = args.output / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        manifest[name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(args.output / package / "src") for package in ("tool-sdk", "tool-ffmpeg")]
    from livepeer_tool_ffmpeg import tool_app

    registry = [
        {
            "name": tool.name,
            "description": tool.description,
            "schema": tool.schema,
            "media_inputs": tool.media_inputs,
            "exactly_one": tool.exactly_one,
            **({"allOf": tool.all_of} if tool.all_of else {}),
        }
        for tool in tool_app.tools
    ]
    for name, value in (("app-config.json", app_config(args.output)), ("tool-registry.json", registry)):
        data = (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()
        (args.output / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()
    (args.output / "source-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"output": str(args.output), "files": len(manifest) - 1}))


if __name__ == "__main__":
    main()
