"""schemas.json and MANIFEST.json (LPA-850): offered = rated, the fal schema projection, and the release hashes.

Run:  python -m pytest prices/test_schemas.py -q
"""
import hashlib
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_manifest  # noqa: E402
import build_schemas as bs  # noqa: E402
import size_variants as sv  # noqa: E402

REPO = HERE.parent
SCHEMAS = json.loads((HERE / "schemas.json").read_text())["caps"]
MODELS = json.loads((REPO / "fal-app" / "models.json").read_text())["models"]
TOOLS = json.loads((REPO / "tool-app" / "capabilities.ffmpeg.json").read_text())
FAL_INPUT = json.loads((HERE / "inputs" / "fal-input-schemas.json").read_text())
FAL_TRIMMED = json.loads((HERE / "inputs" / "fal-schema.json").read_text())


def test_schemas_json_is_what_build_schemas_generates_and_breaks_no_rule():
    assert bs.main(["--check"]) == 0, "run prices/build_schemas.py"


def test_manifest_is_what_build_manifest_generates():
    assert build_manifest.main(["--check"]) == 0, "run prices/build_manifest.py"


def test_the_manifest_hashes_every_file_a_fleet_consumer_reads():
    files = json.loads((HERE / "MANIFEST.json").read_text())["files"]
    assert list(files) == list(build_manifest.FILES)
    for path, digest in files.items():
        assert hashlib.sha256((REPO / path).read_bytes()).hexdigest() == digest, path


def test_every_fal_model_and_every_ffmpeg_tool_has_an_entry():
    tools = {t["name"] for t in TOOLS if t.get("kind", "tool") == "tool"}
    assert set(SCHEMAS) == set(MODELS) | tools
    assert all("input_schema" in SCHEMAS[t] for t in tools)
    unschematized = sorted(c for c in MODELS if "input_schema" not in SCHEMAS[c])
    assert unschematized == sorted(set(MODELS) - set(FAL_INPUT["caps"]))


def test_every_sized_model_lists_its_size_and_exceptions_do_not():
    for cap, e in MODELS.items():
        size = e.get("size") or {}
        if size and not size.get("exception"):
            got = SCHEMAS[cap]["size"]
            assert got["defaults"] == size.get("defaults", {}) and got["max"] == size.get("max"), cap
        else:
            assert "size" not in SCHEMAS[cap], cap


def test_offered_tiers_are_exactly_the_rated_ones_in_the_schema_too():
    """Guard 1 of the design: a tier the table does not rate is never offered (the 1.5k class, LPA-838)."""
    checked = 0
    for cap, row in SCHEMAS.items():
        size = row.get("size")
        if not size or not size["tier_param"]:
            continue
        checked += 1
        tier = MODELS[cap]["size"]["cost"]["tier"]
        for value in size["offered_tiers"]:
            assert sv.request_cost(MODELS[cap]["size"], {tier["param"]: value})[2] != sv.UNPRICED, (cap, value)
        assert row["input_schema"]["properties"][tier["param"]]["enum"] == size["offered_tiers"], cap
        fal_enum = FAL_INPUT["caps"][cap]["fields"][tier["param"]].get("enum") or []
        unrated = [v for v in fal_enum if v not in size["offered_tiers"]]
        for value in unrated:
            assert sv.request_cost(MODELS[cap]["size"], {tier["param"]: value})[2] == sv.UNPRICED, (cap, value)
    assert checked == 38


@pytest.mark.parametrize("cap,unrated", [
    ("flux-3-image-edit", ["1.5k", "2k", "4k"]),
    ("flux-3-image-t2i", ["1.5k", "2k", "4k"]),
    ("flux-3-t2v", ["1440p", "2160p"]),
    ("grok-image-2", ["1.5k"]),
    ("grok-imagine-video", ["480p"]),
    ("minimax-h3-t2v", ["480P", "4K"]),
    ("seedance-25-t2v", ["1080p", "4k"]),
])
def test_the_unrated_tiers_of_the_design_doc_are_not_offered(cap, unrated):
    assert not set(unrated) & set(SCHEMAS[cap]["size"]["offered_tiers"])
    assert not set(unrated) & set(SCHEMAS[cap]["input_schema"]["properties"]["resolution"]["enum"])


def test_seventeen_models_have_a_fal_tier_with_no_rate():
    """Section 8.4 of the design: these tiers stop being offered once the Agent reads schemas.json (PR 4b)."""
    models = set()
    for cap, row in SCHEMAS.items():
        size = row.get("size")
        if size and size["tier_param"]:
            fal_enum = FAL_INPUT["caps"][cap]["fields"][size["tier_param"]].get("enum") or []
            if set(fal_enum) - set(size["offered_tiers"]):
                models.add(cap)
    assert len(models) == 17, sorted(models)


def test_the_trimmed_fal_schema_is_the_projection_of_the_full_one():
    assert FAL_TRIMMED["caps"] == bs.trimmed(FAL_INPUT)


def test_a_drifted_trimmed_schema_or_an_unrated_offer_is_reported():
    models = json.loads(json.dumps({"models": MODELS}))
    trimmed = json.loads(json.dumps(FAL_TRIMMED))
    trimmed["caps"]["flux-3-image-edit"]["fields"]["resolution"]["default"] = "2k"
    doc = json.loads(json.dumps({"caps": SCHEMAS}))
    doc["caps"]["flux-3-image-edit"]["size"]["offered_tiers"].append("2k")
    errors = bs.problems(doc, models, FAL_INPUT, trimmed)
    assert any("flux-3-image-edit: resolution=2k is offered" in e for e in errors)
    assert any("not the trimmed projection" in e and "flux-3-image-edit" in e for e in errors)


# --- the Go conversion (livepeer/agent contracts/embed.go FalSchema.ToJSONSchema) -----------------------------


def test_to_json_schema_follows_the_go_type_rules():
    out = bs.to_json_schema({
        "endpoint": "fal-ai/x",
        "required": ["prompt"],
        "fields": {
            "prompt": {},
            "image_urls": {},
            "mode": {"enum": ["a", "b"]},
            "steps": {"default": 4, "minimum": 1, "maximum": 50},
            "flag": {"default": False},
            "loras": {"default": [], "type": "array", "items": "object", "maxItems": 3},
            "frames": {"type": "array"},
            "size": {"default": {"width": 1}},
            "text": {"type": "string", "maxLength": 10},
        },
    })
    p = out["properties"]
    assert out["type"] == "object" and out["required"] == ["prompt"] and out["x_endpoint"] == "fal-ai/x"
    assert p["prompt"] == {}  # no type evidence: no type (Go would say "string")
    assert p["image_urls"] == {"type": "array", "items": {"type": "string"}}
    assert p["mode"] == {"type": "string", "enum": ["a", "b"]}
    assert p["steps"] == {"type": "number", "default": 4, "minimum": 1, "maximum": 50}
    assert p["flag"] == {"type": "boolean", "default": False}
    assert p["loras"] == {"type": "array", "default": [], "items": {"type": "object"}}  # maxItems is not kept
    assert p["frames"] == {"type": "array", "items": {"type": "string"}}
    assert p["size"] == {"default": {"width": 1}}  # Go sets no type for an object default
    assert p["text"] == {"type": "string", "maxLength": 10}
    assert "required" not in bs.to_json_schema({"required": [], "fields": {}})


def test_an_untyped_source_field_gets_no_string_type():
    """LPA-850 review: an untyped seed must accept a number (bernini-r-edit with seed: 42)."""
    untyped = [(cap, name) for cap, schema in FAL_INPUT["caps"].items()
               for name, f in (schema.get("fields") or {}).items()
               if not f.get("type") and not f.get("enum") and f.get("default") is None and not name.endswith("_urls")]
    assert len(untyped) > 75
    for cap, name in untyped:
        assert "type" not in SCHEMAS[cap]["input_schema"]["properties"][name], (cap, name)
    seeded = [cap for cap, row in SCHEMAS.items() if "seed" in (row.get("input_schema") or {}).get("properties", {})]
    for cap in ["bernini-r-edit", *seeded[:5]]:
        assert SCHEMAS[cap]["input_schema"]["properties"]["seed"].get("type") != "string", cap
