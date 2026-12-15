#!/usr/bin/env python3
"""Build MANIFEST.json: the SHA-256 of every file a fleet consumer reads from an agent-apps release (LPA-850).

    python prices/build_manifest.py          # rewrite MANIFEST.json
    python prices/build_manifest.py --check  # exit 1 if MANIFEST.json differs from the files

simple-infra's agent-fleet/agent-apps.lock.json pins one agent-apps commit and these hashes. sdk-service is built
with the cost function, its table and the schemas of that commit, and the Pulumi program reads the app and tool
lists from it; each file is checked against its hash, so a mismatch fails the build instead of starting stale.
Run it after build_rates.py, sync_prices.py and build_schemas.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys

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
    "fal-app/models.json",
    "tool-app/capabilities.ffmpeg.json",
)


def build(repo: pathlib.Path = REPO) -> dict:
    return {"files": {path: hashlib.sha256((repo / path).read_bytes()).hexdigest() for path in FILES}}


def render(doc: dict) -> str:
    return json.dumps(doc, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail instead of writing when MANIFEST.json differs")
    args = parser.parse_args(argv)
    want = render(build())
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
