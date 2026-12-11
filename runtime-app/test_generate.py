"""Generated deployment and API definitions agree with the bundled catalogs."""
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from openapi_spec import tools_spec


class DefinitionTests(unittest.TestCase):
    def setUp(self):
        self.context = Path(os.environ.get("RUNTIME_APP_TEST_CONTEXT", "/app"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.images = self.root / "images.json"
        self.image = "registry.invalid/apps@sha256:" + "a" * 64
        self.images.write_text(json.dumps({"apps": self.image}))

    def generate(self):
        subprocess.run([
            sys.executable, str(Path(__file__).with_name("generate.py")),
            "--context", str(self.context), "--images", str(self.images),
            "--output", str(self.root),
        ], check=True)

    def test_catalogs_prices_and_secrets(self):
        self.generate()
        self.assertEqual({path.name for path in self.root.glob("*.toml")}, {"fal.toml", "tools.toml", "daydream.toml"})
        fal = tomllib.loads((self.root / "fal.toml").read_text())
        tools = tomllib.loads((self.root / "tools.toml").read_text())
        daydream = tomllib.loads((self.root / "daydream.toml").read_text())
        models = json.loads((self.context / "models.json").read_text(), parse_float=Decimal)["models"]
        capabilities = json.loads((self.context / "tools.json").read_text(), parse_float=Decimal)
        enabled = {name: row for name, row in models.items() if row.get("capacity") != 0}
        self.assertEqual(
            {app["name"]: Decimal(app["price"]["amount"]) for app in fal["apps"]},
            {f"storyboard/fal-{name}": row.get("price", 0) for name, row in enabled.items()}
            | {f"storyboard/fal-{name}--{variant['label']}": variant["price"]
               for name, row in enabled.items() for variant in row.get("size", {}).get("variants", [])},
        )
        self.assertEqual(
            {app["name"]: Decimal(app["price"]["amount"]) for app in tools["apps"]},
            {row["name"]: row.get("price_usd", 0)
             for row in capabilities if row.get("kind", "tool") == "tool"},
        )
        config = json.loads((self.context / "app-config.json").read_text())
        for kind, definition in (("fal", fal), ("tools", tools), ("daydream", daydream)):
            self.assertEqual(definition["runner"]["mode"], "persistent")
            self.assertEqual(definition["container"]["image"], self.image)
            self.assertEqual(len({app["path"] for app in definition["apps"]}), len(definition["apps"]))
            self.assertEqual(
                [{"name": app["name"], "path": app["path"]} for app in definition["apps"]],
                config[kind]["routes"],
            )
            self.assertEqual(definition["instances"]["capacity_per_instance"], config[kind]["capacity"])
            self.assertEqual({app["capacity"] for app in definition["apps"]}, {config[kind]["capacity"]})
        self.assertEqual(fal["container"]["secrets"], [
            {"name": "FAL_KEY", "secret": "lp-app-fal", "key": "credential"},  # pragma: allowlist secret
        ])
        self.assertNotIn("secrets", tools["container"])
        self.assertEqual(tools["container"]["environment"], {"BACKEND_KIND": "tools"})
        self.assertEqual(daydream["name"], "agent-daydream")
        self.assertEqual(daydream["container"]["environment"], {"BACKEND_KIND": "daydream"})
        self.assertEqual(daydream["container"]["secrets"], [
            {"name": "DAYDREAM_API_KEY", "secret": "lp-app-daydream", "key": "credential"},  # pragma: allowlist secret
        ])
        self.assertEqual(daydream["apps"], [{
            "name": "daydream/music", "path": "/apps/o0", "capacity": 3,
            "price": {"amount": "0.0525", "currency": "usd", "unit": "fixed"},
        }])
        self.assertEqual(daydream["instances"]["capacity_per_instance"], 3)

    def test_openapi_specs_match_generated_definitions(self):
        revision = json.loads((self.context / "source-manifest.json").read_text())["source_revision"]
        release = f"https://github.com/livepeer/agent-apps/releases/download/main-{revision}"
        models = json.loads((self.context / "models.json").read_text())["models"]
        self.generate()
        definitions = {
            kind: tomllib.loads((self.root / f"{kind}.toml").read_text())
            for kind in ("fal", "tools", "daydream")
        }
        for kind, definition in definitions.items():
            self.assertEqual(definition["openapi_url"], f"{release}/{kind}.openapi.json")
        fal = definitions["fal"]
        tools = definitions["tools"]
        fal_spec = json.loads((self.root / "fal.openapi.json").read_text())
        tool_spec = json.loads((self.root / "tools.openapi.json").read_text())
        daydream_spec = json.loads((self.root / "daydream.openapi.json").read_text())
        self.assertEqual(set(daydream_spec["paths"]), {"/heartbeat", "/status", "/result", "/generate", "/events"})
        generate = daydream_spec["paths"]["/generate"]["post"]
        song_input = generate["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual([mode["required"] for mode in song_input["oneOf"]], [
            ["prompt"], ["picture"], ["image_url"], ["cue"],
        ])
        self.assertEqual(song_input["dependentRequired"], {"video": ["cue"]})
        for mode in song_input["oneOf"][1:3]:
            self.assertEqual(mode["not"], {"required": ["cue"]})
        self.assertEqual(song_input["oneOf"][-1]["anyOf"], [{"required": ["duration"]}, {"required": ["video"]}])
        self.assertEqual(song_input["oneOf"][-1]["not"]["anyOf"], [{"required": ["picture"]}, {"required": ["image_url"]}])
        daydream_schemas = daydream_spec["components"]["schemas"]
        self.assertEqual(daydream_schemas["DaydreamCue"]["required"], ["caption"])
        song = daydream_schemas["DaydreamResult"]["properties"]["metadata"]["properties"]["daydream"]["properties"]
        self.assertTrue({"cue", "video", "sounds", "sounds_missing", "inputs"} <= song.keys())
        self.assertIn("503", generate["responses"])
        self.assertIn("502", daydream_spec["paths"]["/result"]["get"]["responses"])
        offerings = fal_spec["x-livepeer-offerings"]
        offering_models = {name: row["model_id"] for name, row in offerings.items()}
        self.assertEqual(
            offering_models,
            {app["name"]: models[app["name"].removeprefix("storyboard/fal-").split("--", 1)[0]]["model_id"]
             for app in fal["apps"]},
        )
        self.assertEqual(
            {name: row["size_limit"] for name, row in offerings.items() if "size_limit" in row},
            {f"storyboard/fal-{name}--{variant['label']}": {"kind": row["size"]["rule"]["kind"], "max": variant["max"]}
             for name, row in models.items() if row.get("capacity") != 0
             for variant in row.get("size", {}).get("variants", [])},
        )
        self.assertIn("413", fal_spec["paths"]["/generate"]["post"]["responses"])
        self.assertEqual(offerings["storyboard/fal-flux-schnell"]["input_docs"],
                         "https://fal.ai/models/fal-ai/flux/schnell/api")
        self.assertEqual(set(fal_spec["paths"]), {"/heartbeat", "/status", "/result", "/generate", "/events"})
        self.assertEqual(
            set(tool_spec["paths"]),
            {"/heartbeat", "/status", "/result", "/artifacts/{id}"} | {f"/{app['name']}" for app in tools["apps"]},
        )
        trim = tool_spec["paths"]["/ffmpeg-trim"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        direct, wrapped = trim["anyOf"]
        trim_ref = {"$ref": "#/components/schemas/ffmpeg-trim-params"}
        self.assertEqual(direct, {**trim_ref, "not": {"required": ["params"]}})
        self.assertEqual(wrapped["properties"]["params"], trim_ref)
        schemas = tool_spec["components"]["schemas"]
        params = schemas["ffmpeg-trim-params"]
        self.assertEqual(params["required"], ["start_sec"])
        self.assertEqual(params["properties"]["duration_sec"]["minimum"], 0.05)
        self.assertEqual(params["oneOf"], [{"required": ["end_sec"]}, {"required": ["duration_sec"]}])
        for tool, aliases in (
            ("ffmpeg-trim", ("source_url", "video_url", "url")),
            ("ffprobe-info", ("source_url", "video_url", "audio_url", "url")),
        ):
            choices = schemas[f"{tool}-params"]["allOf"][0]["anyOf"]
            self.assertEqual([choice["required"] for choice in choices], [[alias] for alias in aliases])
        for tool, field in (("ffmpeg-audio-mix", "tracks"), ("ffmpeg-audio-arrange", "segments")):
            self.assertIn("url", schemas[f"{tool}-params"]["properties"][field]["items"]["required"])
        for tool, field in (("ffmpeg-overlay", "track"), ("ffmpeg-burn-subtitles", "cues")):
            self.assertEqual(schemas[f"{tool}-params"]["properties"][field]["minItems"], 1)

    def test_catalog_skew_rejects_unregistered_tools(self):
        with self.assertRaisesRegex(ValueError, "Missing FFmpeg registry entries: ffmpeg-unknown"):
            tools_spec({"ffmpeg-unknown": 0}, [])


if __name__ == "__main__":
    unittest.main()
