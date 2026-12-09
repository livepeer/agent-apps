"""Generated definitions keep provider credentials out of the tool workload."""
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest


class DefinitionTests(unittest.TestCase):
    def test_generated_definitions(self):
        context = Path(os.environ.get("RUNTIME_APP_TEST_CONTEXT", "/app"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = root / "images.json"
            images.write_text(json.dumps({"apps": "registry.invalid/apps@sha256:" + "a" * 64}))
            subprocess.run([
                sys.executable, str(Path(__file__).with_name("generate.py")),
                "--context", str(context), "--images", str(images), "--output", str(root),
            ], check=True, capture_output=True)
            self.assertEqual({path.name for path in root.glob("*.toml")}, {"fal.toml", "tools.toml"})
            fal = tomllib.loads((root / "fal.toml").read_text())
            tools = tomllib.loads((root / "tools.toml").read_text())
            models = json.loads((context / "models.json").read_text(), parse_float=Decimal)["models"]
            capabilities = json.loads((context / "tools.json").read_text(), parse_float=Decimal)
            self.assertEqual(
                {app["name"]: Decimal(app["price"]["amount"]) for app in fal["apps"]},
                {f"storyboard/fal-{name}": row.get("price", 0) for name, row in models.items()}
                | {f"storyboard/fal-{name}--{v['label']}": v["price"]
                   for name, row in models.items() for v in row.get("size", {}).get("variants", [])},
            )
            self.assertEqual(
                {app["name"]: Decimal(app["price"]["amount"]) for app in tools["apps"]},
                {row["name"]: row.get("price_usd", 0)
                 for row in capabilities if row.get("kind", "tool") == "tool"},
            )
            image = json.loads(images.read_text())["apps"]
            for definition in (fal, tools):
                self.assertEqual(definition["runner"]["mode"], "persistent")
                self.assertEqual(definition["container"]["image"], image)
                self.assertEqual(len({app["path"] for app in definition["apps"]}), len(definition["apps"]))
            self.assertEqual(fal["container"]["secrets"], [
                {"name": "FAL_KEY", "secret": "lp-app-fal", "key": "credential"},  # pragma: allowlist secret
            ])
            self.assertNotIn("secrets", tools["container"])
            self.assertEqual(tools["container"]["environment"], {"BACKEND_KIND": "tools"})


if __name__ == "__main__":
    unittest.main()
