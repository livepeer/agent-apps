"""Generated deployment and API definitions agree with the bundled catalogs."""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

from openapi_spec import tools_spec

KINDS = ("fal", "tools", "daydream", "daydream-livepeer")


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
        self.assertEqual({path.name for path in self.root.glob("*.toml")}, {f"{kind}.toml" for kind in KINDS})
        definitions = {kind: tomllib.loads((self.root / f"{kind}.toml").read_text()) for kind in KINDS}
        fal, tools = definitions["fal"], definitions["tools"]
        models = json.loads((self.context / "models.json").read_text(), parse_float=Decimal)["models"]
        paused = set(json.loads(Path(__file__).with_name("paused-fal-base-models.json").read_text()))
        self.assertEqual({name for name, row in models.items() if row.get("managed_base_paused")}, paused)
        shared = json.loads((self.context / "models.json").read_text(), parse_float=Decimal)["shared"]
        self.assertEqual(len(shared["apps"]), 29)
        capabilities = json.loads((self.context / "tools.json").read_text(), parse_float=Decimal)
        # Zero-capacity and unpriced models (the fleet runs those off-chain) are left out of a definition.
        enabled = {name: row for name, row in models.items() if row.get("capacity") != 0 and row.get("price")}
        self.assertEqual(
            {app["name"]: Decimal(app["price"]["amount"]) for app in fal["apps"]},
            {f"storyboard/fal-{name}": row.get("price", 0) for name, row in enabled.items() if name not in paused}
            | {f"storyboard/fal-{name}--{variant['label']}": variant["price"]
               for name, row in enabled.items() for variant in row.get("size", {}).get("variants", [])
               # Input-length variants are listed too: the definition sets FAL_PRICE_GUARD=refuse, so the host reads
               # each input's length and prices the job by it (PR 54).
               if name not in paused or "phase1_max" not in variant}
            # The shared price-step apps (LPA-819 d2): listed for the models.json "shared" block.
            | {f"storyboard/{app['name']}": app["price"] for app in shared["apps"]},
        )
        self.assertEqual(
            {app["name"]: Decimal(app["price"]["amount"]) for app in tools["apps"]},
            {row["name"]: row.get("price_usd", 0)
             for row in capabilities if row.get("kind", "tool") == "tool"},
        )
        config = json.loads((self.context / "app-config.json").read_text())
        all_paths = [app["path"] for definition in definitions.values() for app in definition["apps"]]
        self.assertEqual(len(set(all_paths)), len(all_paths))
        for kind, definition in definitions.items():
            self.assertEqual(definition["runner"]["mode"], "persistent")
            self.assertEqual(definition["container"]["image"], self.image)
            names = [app["name"] for app in definition["apps"]]
            self.assertEqual(names, sorted(set(names)))
            self.assertEqual([app["path"] for app in definition["apps"]],
                             ["/apps/" + name.replace("/", "-") for name in names])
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
        # the models the shared price-step apps may run: every model whose base app fal.toml lists (an operator who
        # removes a model's apps removes it here too; review 2026-12-17)
        bases = {a["name"][len("storyboard/fal-"):] for a in fal["apps"]
                 if a["name"].startswith("storyboard/fal-") and "--" not in a["name"]}
        self.assertEqual(fal["container"]["environment"]["BACKEND_KIND"], "fal")
        self.assertEqual(set(fal["container"]["environment"]["LR_FAL_MODELS"].split(",")), bases)
        # every fal app on a Control Center host, the base app included, refuses a job its price does not cover
        self.assertEqual(fal["container"]["environment"]["FAL_PRICE_GUARD"], "refuse")
        for kind, name in (("daydream", "daydream/music"), ("daydream-livepeer", "daydream/livepeer")):
            daydream = definitions[kind]
            self.assertEqual(daydream["name"], f"agent-{kind}")
            self.assertEqual(daydream["container"]["environment"], {"BACKEND_KIND": kind})
            self.assertEqual(daydream["container"]["secrets"], [
                {"name": "DAYDREAM_API_KEY", "secret": "lp-app-daydream", "key": "credential"},  # pragma: allowlist secret
            ])
            self.assertEqual(daydream["apps"], [{
                "name": name, "path": f"/apps/{name.replace('/', '-')}", "capacity": 1,
                "price": {"amount": "0.1050", "currency": "usd", "unit": "fixed"},
            }])
            self.assertEqual(daydream["instances"]["capacity_per_instance"], 1)

    def test_openapi_specs_match_generated_definitions(self):
        revision = json.loads((self.context / "source-manifest.json").read_text())["source_revision"]
        release = f"https://github.com/livepeer/agent-apps/releases/download/main-{revision}"
        models = json.loads((self.context / "models.json").read_text())["models"]
        self.generate()
        definitions = {
            kind: tomllib.loads((self.root / f"{kind}.toml").read_text())
            for kind in KINDS
        }
        for kind, definition in definitions.items():
            self.assertEqual(definition["openapi_url"], f"{release}/{kind}.openapi.json")
        fal = definitions["fal"]
        tools = definitions["tools"]
        fal_spec = json.loads((self.root / "fal.openapi.json").read_text())
        tool_spec = json.loads((self.root / "tools.openapi.json").read_text())
        daydream_spec = json.loads((self.root / "daydream.openapi.json").read_text())
        wrapper_spec = json.loads((self.root / "daydream-livepeer.openapi.json").read_text())
        common = {"/heartbeat", "/job/stop", "/v1/plan", "/v1/uploads", "/v1/songs/{id}/{n}/edit"}
        self.assertEqual(set(daydream_spec["paths"]), common | {"/v1/songs", "/v1/songs/{id}"})
        self.assertEqual(set(wrapper_spec["paths"]), common | {"/status", "/result", "/generate", "/events"})
        for spec in (daydream_spec, wrapper_spec):
            edit = spec["paths"]["/v1/songs/{id}/{n}/edit"]["post"]
            edit_input = edit["requestBody"]["content"]["application/json"]["schema"]
            self.assertIn("edit_token", edit_input["required"])
            self.assertIn("202", edit["responses"])
        native_submit = daydream_spec["paths"]["/v1/songs"]["post"]
        wrapper_submit = wrapper_spec["paths"]["/generate"]["post"]
        wrapper_input = wrapper_submit["requestBody"]["content"]["application/json"]["schema"]
        lyrics_pattern = wrapper_input["properties"]["lyrics_prompt"]["pattern"]
        self.assertIsNotNone(re.fullmatch(lyrics_pattern, "[Instrumental]"))
        self.assertIsNone(re.fullmatch(lyrics_pattern, "Write a chorus"))
        daydream_schemas = daydream_spec["components"]["schemas"]
        inputs = daydream_schemas["DaydreamInput"]["properties"]
        self.assertEqual(inputs["variations"]["const"], 1)
        self.assertTrue({"reference", "chords", "picture", "cue", "plan_id", "video"} <= inputs.keys())
        self.assertEqual(daydream_schemas["DaydreamCue"]["properties"]["accents"]["maxItems"], 60)
        self.assertIn("503", native_submit["responses"])
        self.assertIn("503", wrapper_spec["paths"]["/result"]["get"]["responses"])
        offerings = fal_spec["x-livepeer-offerings"]
        offering_models = {name: row["model_id"] for name, row in offerings.items() if not row.get("shared")}
        self.assertEqual(offering_models["storyboard/fal-gemini-text"], "fal-ai/any-llm")
        self.assertEqual(offering_models["storyboard/fal-gemini-text-openrouter"], "openrouter/router")
        self.assertEqual(
            offering_models,
            {app["name"]: models[app["name"].removeprefix("storyboard/fal-").split("--", 1)[0]]["model_id"]
             for app in fal["apps"] if not app["name"].startswith("storyboard/falpay-")},
        )
        self.assertEqual({n for n, row in offerings.items() if row.get("shared")},
                         {a["name"] for a in fal["apps"] if a["name"].startswith("storyboard/falpay-")})
        self.assertEqual(offerings["storyboard/falpay-c2"], {"shared": True, "model_from": "capability"})
        # LPA-819 phase 2: variants are priced by cost, so no offering carries a size limit.
        self.assertFalse([name for name, row in offerings.items() if "size_limit" in row])
        self.assertIn("413", fal_spec["paths"]["/generate"]["post"]["responses"])
        self.assertEqual(offerings["storyboard/fal-flux-3-image-t2i"]["input_docs"],
                         "https://fal.ai/models/blackforestlabs/flux-3/text-to-image/api")
        self.assertEqual(set(fal_spec["paths"]), {"/heartbeat", "/status", "/result", "/generate", "/events", "/job/stop"})
        self.assertEqual(
            set(tool_spec["paths"]),
            {"/heartbeat", "/status", "/result", "/artifacts/{id}", "/job/stop"}
            | {f"/{app['name']}" for app in tools["apps"]},
        )
        for spec in (fal_spec, tool_spec, daydream_spec, wrapper_spec):
            self.assertEqual(spec["security"], [{"AppJobId": []}])
            self.assertEqual(spec["components"]["securitySchemes"]["AppJobId"]["name"], "App-Job-Id")
        schemas = tool_spec["components"]["schemas"]
        params = schemas["ffmpeg-trim-params"]
        self.assertEqual(params["required"], ["start_sec"])
        self.assertEqual(params["properties"]["duration_sec"]["minimum"], 0.05)
        self.assertEqual(params["oneOf"], [{"required": ["end_sec"]}, {"required": ["duration_sec"]}])
        reframe_params = schemas["ffmpeg-reframe-params"]
        reframe = reframe_params["properties"]
        self.assertIsNotNone(re.fullmatch(reframe["aspect"]["pattern"], "7:5"))
        self.assertIsNone(re.fullmatch(reframe["aspect"]["pattern"], "7:0"))
        self.assertEqual([reframe[key]["multipleOf"] for key in ("width", "height")], [2, 2])
        self.assertEqual(reframe_params["allOf"][0]["then"]["required"], ["width", "height"])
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
