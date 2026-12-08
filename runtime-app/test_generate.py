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
            command = [
                sys.executable, str(Path(__file__).with_name("generate.py")),
                "--context", str(context), "--images", str(images),
            ]
            subprocess.run([*command, "--output", str(root), "--all"], check=True, capture_output=True)
            fal = tomllib.loads((root / "fal.toml").read_text())
            tools = tomllib.loads((root / "tools.toml").read_text())
            models = json.loads((context / "models.json").read_text(), parse_float=Decimal)["models"]
            capabilities = json.loads((context / "tools.json").read_text(), parse_float=Decimal)
            self.assertEqual(
                {app["name"]: Decimal(app["price"]["amount"]) for app in fal["apps"]},
                {f"storyboard/fal-{name}": row.get("price", 0) for name, row in models.items()},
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

            smoke = root / "smoke"
            subprocess.run([*command, "--output", str(smoke)], check=True, capture_output=True)
            self.assertEqual(tomllib.loads((smoke / "tools.toml").read_text()), tools)
            fal_smoke = tomllib.loads((smoke / "fal.toml").read_text())
            self.assertEqual(
                [app["name"] for app in fal_smoke["apps"]],
                ["storyboard/fal-flux-schnell", "storyboard/fal-gemini-text"],
            )


if __name__ == "__main__":
    unittest.main()
