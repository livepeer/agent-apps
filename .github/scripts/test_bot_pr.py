"""bot_pr.py: one bot PR per drift; a new drift supersedes the old PR; nothing is force-pushed or merged."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bot_pr  # noqa: E402

PRS = [{"number": 7, "headRefName": "bot/fal-price-sync-aaaaaaaaaaaa", "url": "u7"},
       {"number": 8, "headRefName": "bot/fal-price-sync-bbbbbbbbbbbb", "url": "u8"}]
OPEN = ["open", "--repo", "o/r", "--prefix", "bot/fal-price-sync", "--label", "fal-price-sync",
        "--title", "t", "--body-file", "b.md", "--message", "m", "--path", "caps.json"]


class Recorder:
    def __init__(self, prs, staged="caps.json"):
        self.calls, self.prs, self.staged = [], prs, staged

    def __call__(self, *cmd, cwd=None, check=True):
        self.calls.append(cmd)
        if cmd[:3] == ("gh", "pr", "list"):
            return json.dumps(self.prs)
        if cmd[:3] == ("git", "diff", "--cached"):
            return self.staged
        if cmd[:3] == ("gh", "pr", "create"):
            return "u9"
        return ""

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == prefix]


class BotPrTest(unittest.TestCase):
    def test_plan_finds_the_pr_on_this_branch_and_the_ones_it_supersedes(self):
        mine, older = bot_pr.plan(PRS, "bot/fal-price-sync-aaaaaaaaaaaa")
        self.assertEqual(mine["number"], 7)
        self.assertEqual([p["number"] for p in older], [8])

    def test_same_drift_only_refreshes_the_open_pr(self):
        rec = Recorder(PRS)
        with mock.patch.object(bot_pr, "sh", rec):
            bot_pr.main([*OPEN, "--key", "a" * 64])
        self.assertTrue(rec.ran("gh", "pr", "edit", "7"))
        self.assertFalse(rec.ran("git", "push"))
        self.assertFalse(rec.ran("gh", "pr", "close"))

    def test_new_drift_pushes_a_new_branch_and_closes_the_old_prs(self):
        rec = Recorder(PRS)
        with mock.patch.object(bot_pr, "sh", rec):
            bot_pr.main([*OPEN, "--key", "c" * 64, "--label", "host underpaid: urgent"])
        push = rec.ran("git", "push")
        self.assertEqual(push, [("git", "push", "origin", "HEAD:refs/heads/bot/fal-price-sync-cccccccccccc")])
        self.assertNotIn("--force", " ".join(push[0]))
        create = rec.ran("gh", "pr", "create")[0]
        self.assertIn("host underpaid: urgent", create)
        self.assertEqual(sorted(c[3] for c in rec.ran("gh", "pr", "close")), ["7", "8"])
        self.assertFalse([c for c in rec.calls if "merge" in c])

    def test_nothing_staged_opens_nothing(self):
        rec = Recorder([], staged="")
        with mock.patch.object(bot_pr, "sh", rec):
            bot_pr.main([*OPEN, "--key", "d" * 64])
        self.assertFalse(rec.ran("git", "push"))
        self.assertFalse(rec.ran("gh", "pr", "create"))

    def test_close_stale_closes_only_this_bots_branches(self):
        rec = Recorder([*PRS, {"number": 9, "headRefName": "someone/else", "url": "u"}])
        with mock.patch.object(bot_pr, "sh", rec):
            bot_pr.main(["close-stale", "--repo", "o/r", "--prefix", "bot/fal-price-sync", "--label",
                         "fal-price-sync", "--comment", "no drift"])
        self.assertEqual(sorted(c[3] for c in rec.ran("gh", "pr", "close")), ["7", "8"])


if __name__ == "__main__":
    unittest.main()
