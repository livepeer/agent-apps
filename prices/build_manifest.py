#!/usr/bin/env python3
"""Build MANIFEST.json: the SHA-256 of every file a fleet consumer reads from an agent-apps release (LPA-850).

    python prices/build_manifest.py          # rewrite MANIFEST.json
    python prices/build_manifest.py --check  # exit 1 if MANIFEST.json differs from the files

simple-infra's agent-fleet/agent-apps.lock.json pins one agent-apps commit and these hashes. sdk-service is built
with the cost function, its table and the schemas of that commit, and the Pulumi program reads the app and tool
lists from it; each file is checked against its hash, so a mismatch fails the build instead of starting stale.
Run it after build_rates.py, sync_prices.py, build_schemas.py and build_model_cards.py.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import pathlib
import sys
import tarfile

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
MANIFEST = HERE / "MANIFEST.json"

# Repository-relative paths, in the order the contract lists them.
FILES = (
    "prices/size_variants.json",
    "prices/size_variants.py",
    "prices/size_phase1.py",
    "prices/phase1_payloads.py",
    "prices/schemas.json",
    "prices/model_cards.json",
    "fal-app/models.json",
    "tool-app/capabilities.ffmpeg.json",
)


def load_files_and_manifest(repo: pathlib.Path) -> tuple[dict[str, bytes], dict]:
    files = {path: (repo / path).read_bytes() for path in FILES}
    manifest = {"files": {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}}
    return files, manifest


def render(doc: dict) -> str:
    return json.dumps(doc, indent=2) + "\n"


def write_bundle(repo: pathlib.Path, output: pathlib.Path, repository: str, commit: str) -> None:
    """Package the same bytes the tracked fleet manifest verifies."""
    files, manifest = load_files_and_manifest(repo)
    if (repo / "prices/MANIFEST.json").read_bytes() != render(manifest).encode():
        raise ValueError("prices/MANIFEST.json differs from the files; run prices/build_manifest.py")
    files["prices/MANIFEST.json"] = render({"version": 1, "repo": repository, "commit": commit, **manifest}).encode()
    with output.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for path, data in sorted(files.items()):
                member = tarfile.TarInfo(path)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail instead of writing when MANIFEST.json differs")
    mode.add_argument("--bundle", type=pathlib.Path, help="package the verified files for GITHUB_REPOSITORY at GITHUB_SHA")
    args = parser.parse_args(argv)
    if args.bundle:
        try:
            write_bundle(REPO, args.bundle, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"])
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")
        return 0
    _, manifest = load_files_and_manifest(REPO)
    want = render(manifest)
    current = MANIFEST.read_text() if MANIFEST.exists() else ""
    if current == want:
        return 0
    if args.check:
        print("MANIFEST.json differs from the files; run prices/build_manifest.py", file=sys.stderr)
        return 1
    MANIFEST.write_text(want)
    return 0


if __name__ == "__main__":
    sys.exit(main())
