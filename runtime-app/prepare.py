#!/usr/bin/env python3
"""Assemble the managed image context from the agent-apps checkout."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess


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
        for name in ("entry.py", "worker.py", "supervise.py", "Dockerfile")
    }
    files.update({
        "fal_app.py": repo / "fal-app/app.py",
        "models.json": repo / "fal-app/models.json",
        "size_variants.py": repo / "fal-app/size_variants.py",
        "variants.json": repo / "fal-app/variants.json",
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
    (args.output / "source-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"output": str(args.output), "files": len(files)}))


if __name__ == "__main__":
    main()
