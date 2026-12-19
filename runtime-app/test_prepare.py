"""Managed routes are determined by the active offerings in the build context."""
import json
from pathlib import Path
import tempfile
import unittest

from prepare import app_config


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.context = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.context / "models.json").write_text(json.dumps({"models": {
            "text": {"price": 1},
            "disabled": {"price": 1, "capacity": 0},
        }}))

    def config(self, *names):
        (self.context / "tools.json").write_text(json.dumps([{"name": name} for name in names]))
        return app_config(self.context)

    def test_routes_depend_only_on_active_names(self):
        config = self.config("z", "a/b")
        self.assertEqual(config, self.config("a/b", "z"))
        routes = config["tools"]["routes"]
        self.assertEqual(routes, [{"name": "a/b", "path": "/apps/a-b"}, {"name": "z", "path": "/apps/z"}])
        self.assertEqual(self.config("z", "middle", "a/b")["tools"]["routes"][::2], routes)
        self.assertEqual(self.config("storyboard-fal-disabled")["fal"]["routes"], [
            {"name": "storyboard/fal-text", "path": "/apps/storyboard-fal-text"},
        ])

    def test_rejects_invalid_names_and_collisions_across_backends(self):
        for name in ("bad name", "o123", "a//b", "a/../b", "x%2Fy", "x?", "a/", "a" * 129):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Invalid managed app"):
                self.config(name)
        for names in (("a/b", "a-b"), ("storyboard-fal-text",), ("daydream/music",)):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "is shared by"):
                self.config(*names)

    def test_duplicates_fail_before_catalog_rows_can_overwrite_each_other(self):
        with self.assertRaisesRegex(ValueError, "Duplicate catalog entry"):
            self.config("trim", "trim")
        (self.context / "models.json").write_text(json.dumps({"models": {
            "text": {"price": 1, "model_id": "m", "size": {"variants": [{"label": "c2", "price": 2}]}},
            "text--c2": {"price": 3},
        }}))
        with self.assertRaisesRegex(ValueError, "Duplicate catalog entry"):
            self.config()
