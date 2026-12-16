#!/usr/bin/env python3
"""Open (or keep) ONE bot PR per drift, and close the ones it supersedes. Never merges, never force-pushes.

    python3 .github/scripts/bot_pr.py open --repo livepeer/agent-apps --checkout . --prefix bot/fal-price-sync \
        --key <fingerprint> --title "..." --body-file report.md --label fal-price-sync [--label "host underpaid: urgent"] \
        --message "prices: fal price sync" --path caps.json --path prices ...
    python3 .github/scripts/bot_pr.py close-stale --repo livepeer/agent-apps --prefix bot/fal-price-sync \
        --label fal-price-sync --comment "fal no longer drifts from main"

Each drift gets its own branch, `<prefix>-<key[:12]>`, so a push is always a new branch (no force-push):
  - an open PR already on that branch: its body and labels are refreshed, nothing is pushed;
  - otherwise the paths are committed on that branch, pushed, a PR is opened, and every other open PR carrying the
    label is closed as superseded (its branch deleted).
Uses `gh` with GH_TOKEN (a token whose pushes and PRs trigger CI: a PR opened with the workflow's own GITHUB_TOKEN
runs no checks). Prints `pr=<url>`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

LABEL_COLORS = {"host underpaid: urgent": "b60205"}


def sh(*cmd: str, cwd: str | None = None, check: bool = True) -> str:
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if check and res.returncode:
        raise SystemExit(f"{' '.join(cmd[:3])} ... failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def open_prs(repo: str, label: str) -> list[dict]:
    out = sh("gh", "pr", "list", "-R", repo, "--state", "open", "--label", label, "--limit", "50",
             "--json", "number,headRefName,url")
    return json.loads(out or "[]")


def plan(prs: list[dict], branch: str) -> tuple[dict | None, list[dict]]:
    """(the open PR already on `branch`, the open PRs it supersedes)."""
    mine = next((p for p in prs if p["headRefName"] == branch), None)
    return mine, [p for p in prs if p["headRefName"] != branch]


def ensure_labels(repo: str, labels: list[str]) -> None:
    for label in labels:
        sh("gh", "label", "create", label, "-R", repo, "--force", "--color", LABEL_COLORS.get(label, "0e8a16"),
           check=False)


def cmd_open(a: argparse.Namespace) -> int:
    branch = f"{a.prefix}-{a.key[:12]}"
    ensure_labels(a.repo, a.label)
    mine, older = plan(open_prs(a.repo, a.label[0]), branch)
    if mine:
        sh("gh", "pr", "edit", str(mine["number"]), "-R", a.repo, "--body-file", a.body_file,
           *[x for label in a.label for x in ("--add-label", label)])
        print(f"pr={mine['url']}")
        return 0
    sh("git", "switch", "-c", branch, cwd=a.checkout)
    sh("git", "add", "--", *a.path, cwd=a.checkout)
    if not sh("git", "diff", "--cached", "--name-only", cwd=a.checkout):
        print("nothing to commit", file=sys.stderr)
        return 0
    sh("git", "-c", "user.name=agent-apps-bot", "-c", "user.email=agent-apps-bot@users.noreply.github.com",
       "commit", "-m", a.message, cwd=a.checkout)
    sh("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=a.checkout)
    labels = [x for label in a.label for x in ("--label", label)]
    url = sh("gh", "pr", "create", "-R", a.repo, "--base", a.base, "--head", branch, "--title", a.title,
             "--body-file", a.body_file, *labels)
    for pr in older:
        sh("gh", "pr", "close", str(pr["number"]), "-R", a.repo, "--delete-branch",
           "--comment", f"Superseded by {url}.", check=False)
    print(f"pr={url}")
    return 0


def cmd_close_stale(a: argparse.Namespace) -> int:
    for pr in open_prs(a.repo, a.label[0]):
        if pr["headRefName"].startswith(a.prefix + "-"):
            sh("gh", "pr", "close", str(pr["number"]), "-R", a.repo, "--delete-branch", "--comment", a.comment,
               check=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("open", "close-stale"):
        p = sub.add_parser(name)
        p.add_argument("--repo", required=True)
        p.add_argument("--prefix", required=True)
        p.add_argument("--label", action="append", required=True, help="the first label identifies the bot's PRs")
    o = sub.choices["open"]
    o.add_argument("--checkout", default=".")
    o.add_argument("--key", required=True)
    o.add_argument("--title", required=True)
    o.add_argument("--body-file", required=True)
    o.add_argument("--message", required=True)
    o.add_argument("--path", action="append", required=True)
    o.add_argument("--base", default="main")
    sub.choices["close-stale"].add_argument("--comment", required=True)
    a = parser.parse_args(argv)
    if a.cmd == "open" and len(a.key) < 12:
        parser.error("--key must be at least 12 characters")
    return cmd_open(a) if a.cmd == "open" else cmd_close_stale(a)


if __name__ == "__main__":
    sys.exit(main())
