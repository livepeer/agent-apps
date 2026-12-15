#!/usr/bin/env python3
"""Compare an sdk-service's /capabilities with this release's prices/schemas.json (LPA-850, LPA-855).

    python3 prices/check_caps.py --sdk https://sdk.staging.example [--baseline caps-before.json]

For every capability in schemas.json it compares output_kind, modality, unit_kind, status, replacement, input_schema
and size.offered_tiers with the SDK's row, and reports capabilities missing on either side. With --baseline (a saved
earlier /capabilities) it also diffs the capability names. Exit 1 on any mismatch. Stdlib only; no auth is sent
(pass --bearer-env NAME to send the token in that environment variable).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.request

SCHEMAS = pathlib.Path(__file__).resolve().parent / "schemas.json"
FIELDS = ("output_kind", "modality", "unit_kind", "status", "replacement", "input_schema")


def rows_of(body) -> dict[str, dict]:
    """{name: row} from a /capabilities body: a list of rows, {"capabilities": [...]}, or a {name: row} object."""
    if isinstance(body, dict) and isinstance(body.get("capabilities"), (list, dict)):
        body = body["capabilities"]
    if isinstance(body, dict):
        return {k: v for k, v in body.items() if isinstance(v, dict)}
    return {r.get("name") or r.get("capability"): r for r in body if isinstance(r, dict)}


def tiers(row: dict):
    return (row.get("size") or {}).get("offered_tiers")


def compare(want: dict[str, dict], got: dict[str, dict], baseline: dict[str, dict] | None = None) -> list[str]:
    out = [f"{c}: in schemas.json, missing from the SDK" for c in sorted(set(want) - set(got))]
    out += [f"{c}: served by the SDK, not in schemas.json" for c in sorted(set(got) - set(want))]
    for cap in sorted(set(want) & set(got)):
        for field in FIELDS:
            if want[cap].get(field) != got[cap].get(field):
                out.append(f"{cap}: {field} differs (release {want[cap].get(field)!r}, SDK {got[cap].get(field)!r})")
        if tiers(want[cap]) != tiers(got[cap]):
            out.append(f"{cap}: size.offered_tiers differs (release {tiers(want[cap])!r}, SDK {tiers(got[cap])!r})")
    if baseline is not None:
        out += [f"{c}: in the baseline, gone from the SDK" for c in sorted(set(baseline) - set(got))]
        out += [f"{c}: new since the baseline" for c in sorted(set(got) - set(baseline))]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk", required=True, help="sdk-service base URL")
    parser.add_argument("--baseline", type=pathlib.Path, help="a saved earlier /capabilities body")
    parser.add_argument("--bearer-env", help="name of an env var holding a bearer token")
    args = parser.parse_args(argv)
    headers = {"Authorization": f"Bearer {os.environ.get(args.bearer_env, '')}"} if args.bearer_env else {}
    with urllib.request.urlopen(urllib.request.Request(args.sdk.rstrip("/") + "/capabilities", headers=headers),
                                timeout=30) as res:  # noqa: S310 - an operator-given URL
        got = rows_of(json.loads(res.read()))
    want = json.loads(SCHEMAS.read_text())["caps"]
    baseline = rows_of(json.loads(args.baseline.read_text())) if args.baseline else None
    problems = compare(want, got, baseline)
    for p in problems:
        print(f"FAIL {p}", file=sys.stderr)
    print(f"{len(want)} caps in schemas.json, {len(got)} served by the SDK, {len(problems)} mismatches")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
