"""schemas.json and MANIFEST.json (LPA-850): offered = rated, the fal schema projection, and the release hashes.

Run:  python -m pytest prices/test_schemas.py -q
"""
import hashlib
import json
import pathlib
import subprocess
import sys
import tarfile

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_manifest  # noqa: E402
import build_schemas as bs  # noqa: E402
import size_variants as sv  # noqa: E402

REPO = HERE.parent
BUNDLE_REPOSITORY = "livepeer/agent-apps"
BUNDLE_COMMIT = "a" * 40
SCHEMAS = json.loads((HERE / "schemas.json").read_text())["caps"]
MODELS = json.loads((REPO / "fal-app" / "models.json").read_text())["models"]
SDK_MODELS = {cap: entry for cap, entry in MODELS.items() if not entry.get("managed_only")}
TOOLS = json.loads((REPO / "tool-app" / "capabilities.ffmpeg.json").read_text())
FAL_INPUT = json.loads((HERE / "inputs" / "fal-input-schemas.json").read_text())


def test_schemas_json_is_what_build_schemas_generates_and_breaks_no_rule():
    assert bs.main(["--check"]) == 0, "run prices/build_schemas.py"


def test_manifest_is_what_build_manifest_generates():
    assert build_manifest.main(["--check"]) == 0, "run prices/build_manifest.py"


def test_the_manifest_hashes_every_file_a_fleet_consumer_reads():
    files = json.loads((HERE / "MANIFEST.json").read_text())["files"]
    assert list(files) == list(build_manifest.FILES)
    for path, digest in files.items():
        assert hashlib.sha256((REPO / path).read_bytes()).hexdigest() == digest, path


def test_bundle_is_deterministic_and_carries_the_exact_locked_bytes(tmp_path, monkeypatch):
    manifest_path = "prices/MANIFEST.json"
    tracked = json.loads((REPO / manifest_path).read_bytes())
    first = tmp_path / "fleet-data-v1.tar.gz"
    second = tmp_path / "another-name.tar.gz"

    monkeypatch.setenv("GITHUB_REPOSITORY", BUNDLE_REPOSITORY)
    monkeypatch.setenv("GITHUB_SHA", BUNDLE_COMMIT)
    subprocess.run([sys.executable, str(HERE / "build_manifest.py"), "--bundle", str(first)], check=True)
    build_manifest.write_bundle(REPO, second, BUNDLE_REPOSITORY, BUNDLE_COMMIT)

    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as bundle:
        assert bundle.getnames() == sorted([manifest_path, *tracked["files"]])
        assert all(member.isfile() and member.mtime == 0 for member in bundle)
        assert json.load(bundle.extractfile(manifest_path)) == {
            "version": 1, "repo": BUNDLE_REPOSITORY, "commit": BUNDLE_COMMIT, **tracked,
        }
        for path in tracked["files"]:
            assert bundle.extractfile(path).read() == (REPO / path).read_bytes()


def test_bundle_refuses_stale_manifest_before_writing(tmp_path):
    repo = tmp_path / "source"
    for path in (*build_manifest.FILES, "prices/MANIFEST.json"):
        dest = repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((REPO / path).read_bytes())
    (repo / build_manifest.FILES[0]).write_bytes(b"changed")
    output = tmp_path / "fleet-data-v1.tar.gz"

    with pytest.raises(ValueError, match="MANIFEST.json differs"):
        build_manifest.write_bundle(repo, output, BUNDLE_REPOSITORY, BUNDLE_COMMIT)
    assert not output.exists()


def test_every_fal_model_and_every_ffmpeg_tool_has_an_entry():
    tools = {t["name"] for t in TOOLS if t.get("kind", "tool") == "tool"}
    assert set(SCHEMAS) == set(SDK_MODELS) | tools
    assert all("input_schema" in SCHEMAS[t] for t in tools)
    unschematized = sorted(c for c in SDK_MODELS if "input_schema" not in SCHEMAS[c])
    assert unschematized == sorted(set(SDK_MODELS) - set(FAL_INPUT["caps"]))


def test_every_sized_model_lists_its_size_and_exceptions_do_not():
    for cap, e in SDK_MODELS.items():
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
        assert bs.tier_enum(row["input_schema"]["properties"][tier["param"]]) == size["offered_tiers"], cap
        fal_enum = FAL_INPUT["caps"][cap]["fields"][tier["param"]].get("enum") or []
        unrated = [v for v in fal_enum if v not in size["offered_tiers"]]
        for value in unrated:
            assert sv.request_cost(MODELS[cap]["size"], {tier["param"]: value})[2] == sv.UNPRICED, (cap, value)
    # LPA-855 M4: + kling-45-t2v/-i2v, happywan-t2v/-i2v/-edit/-extend/-ref2v, nano-banana-3(-edit); LPA-819 fal-billing
    # eval: + the 12 ltx-q models, priced by resolution (their real output size); 2026-12-17: + happywan-prime-t2v/-i2v/
    # -ref2v and pixverse-v7-t2v/-i2v/-ref2v (resolution), seed3d-3-i3d (geometry_quality); + pixverse-i2v,
    # pixverse-transition and ray-32-i2v, priced by resolution as fal bills them; 2026-12-18: + seedance-26-t2v/-i2v/
    # -ref2v (720p only)
    assert checked == 72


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
    assert not set(unrated) & set(bs.tier_enum(SCHEMAS[cap]["input_schema"]["properties"]["resolution"]))


def test_nineteen_models_have_a_fal_tier_with_no_rate():
    """Section 8.4 of the design: these tiers stop being offered once the Agent reads schemas.json (PR 4b)."""
    models = set()
    for cap, row in SCHEMAS.items():
        size = row.get("size")
        if size and size["tier_param"]:
            fal_enum = FAL_INPUT["caps"][cap]["fields"][size["tier_param"]].get("enum") or []
            if set(fal_enum) - set(size["offered_tiers"]):
                models.add(cap)
    # 19: the 17 of the design doc, plus nano-banana-3 and -edit, offered at 1K only (owner 2026-12-16; 2K+ unmeasured).
    # 22: + seedance-26-t2v/-i2v/-ref2v, offered at 720p only (2026-12-18; fal publishes no 1080p/4K output size).
    assert len(models) == 22, sorted(models)


def test_an_unrated_offer_is_reported():
    models = json.loads(json.dumps({"models": MODELS}))
    doc = json.loads(json.dumps({"caps": SCHEMAS}))
    doc["caps"]["flux-3-image-edit"]["size"]["offered_tiers"].append("2k")
    errors = bs.problems(doc, models, FAL_INPUT)
    assert any("flux-3-image-edit: resolution=2k is offered" in e for e in errors)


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
    assert p["loras"] == {"type": "array", "default": [], "items": {"type": "object"}, "maxItems": 3}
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
        if (MODELS.get(cap) or {}).get("guard"):
            continue  # fal-app's guard limits it as text (apply_guard): a string
        assert "type" not in SCHEMAS[cap]["input_schema"]["properties"][name], (cap, name)
    seeded = [cap for cap, row in SCHEMAS.items() if "seed" in (row.get("input_schema") or {}).get("properties", {})]
    for cap in ["bernini-r-edit", *seeded[:5]]:
        assert SCHEMAS[cap]["input_schema"]["properties"]["seed"].get("type") != "string", cap


def test_list_and_text_limits_are_carried_through():
    out = bs.to_json_schema({"fields": {"refs": {"type": "array", "minItems": 1, "maxItems": 4},
                                        "text": {"type": "string", "minLength": 2, "maxLength": 9}}})
    assert out["properties"]["refs"] == {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4}
    assert out["properties"]["text"] == {"type": "string", "minLength": 2, "maxLength": 9}
    carried = sum(1 for row in SCHEMAS.values()
                  for prop in (row.get("input_schema") or {}).get("properties", {}).values() if "maxItems" in prop)
    assert carried >= 48


def test_a_tier_parameter_missing_from_fal_schema_is_an_error_not_a_guess():
    fal_input = json.loads(json.dumps(FAL_INPUT))
    del fal_input["caps"]["flux-3-image-edit"]["fields"]["resolution"]
    tools = json.loads((REPO / "tool-app" / "capabilities.ffmpeg.json").read_text())
    tool_input = json.loads((HERE / "inputs" / "tool-input-schemas.json").read_text())
    doc = bs.build({"models": MODELS}, fal_input, tool_input, tools, json.loads(bs.FAL_CUSTOM.read_text()))
    assert "resolution" not in doc["caps"]["flux-3-image-edit"]["input_schema"]["properties"]
    errors = bs.problems(doc, {"models": MODELS}, fal_input)
    assert any("flux-3-image-edit: the priced tier parameter resolution is not in fal's input schema" in e
               for e in errors)


@pytest.mark.parametrize("cap", ["qwen-image-3-t2i", "qwen-image-3-edit"])
def test_a_custom_size_the_table_prices_is_offered_as_well_as_the_presets(cap):
    """Copilot review on #15: qwen-image-3 rates a custom {width, height}; the schema must not refuse it."""
    jsonschema = pytest.importorskip("jsonschema")
    prop = SCHEMAS[cap]["input_schema"]["properties"]["image_size"]
    assert bs.tier_enum(prop) == SCHEMAS[cap]["size"]["offered_tiers"]
    schema = {"type": "object", "properties": {"image_size": prop}}
    size = MODELS[cap]["size"]
    for value in ({"width": 1024, "height": 768}, "square_hd", "landscape_16_9"):
        jsonschema.validate({"image_size": value}, schema)
        assert sv.request_cost(size, {"image_size": value, "image_url": "https://x/a.png"})[2] is None, value
    for value in ("auto", {"width": 1024}, 7):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"image_size": value}, schema)


def test_an_enum_mixing_json_types_gives_no_type():
    """Copilot review on #15: ltx-25 duration is [6, 8, ..., "auto"]; `type: number` would refuse "auto"."""
    out = bs.to_json_schema({"fields": {"duration": {"enum": [6, 8, "auto"], "default": "auto"},
                                        "mode": {"enum": ["a", "b"]}, "flag": {"enum": [True, False]}}})
    p = out["properties"]
    assert p["duration"] == {"enum": [6, 8, "auto"], "default": "auto"}
    assert p["mode"]["type"] == "string" and p["flag"]["type"] == "boolean"
    # LPA-819 v5: the published schemas drop "auto", so the remaining lengths share one type.
    for cap in ("ltx-25-i2v-fast", "ltx-25-i2v-pro", "ltx-25-t2v-fast", "ltx-25-t2v-pro"):
        prop = SCHEMAS[cap]["input_schema"]["properties"]["duration"]
        assert "auto" not in prop["enum"] and prop["type"] == "number" and prop["default"] == 6, cap  # fal's shortest


def test_no_duration_offers_auto_or_a_length_above_the_max():
    """LPA-819 v5: "auto" is billed at the longest length and the Agent always sends one, so no released schema
    offers it; a duration enum stops at the model's max (lowered so its biggest job fits one payment)."""
    for cap, row in SCHEMAS.items():
        props = (row.get("input_schema") or {}).get("properties") or {}
        for name in bs.DURATION_PARAMS:
            prop = props.get(name)
            if not prop:
                continue
            assert "auto" not in [str(v).lower() for v in prop.get("enum") or []], (cap, name)
            assert str(prop.get("default", "")).lower() != "auto", (cap, name)
            size = row.get("size") or {}
            if size.get("max") is not None and prop.get("enum") and MODELS[cap]["size"]["rule"].get("param") == name:
                assert all(sv._number(v) <= size["max"] for v in prop["enum"]), (cap, name)
    seedance = SCHEMAS["seedance-25-i2v"]
    assert seedance["size"]["max"] == 30 and not seedance["size"].get("tier_max")  # 720p 30 s is $14.19, under $15
    assert seedance["input_schema"]["properties"]["duration"]["enum"][-1] == "30"


@pytest.mark.parametrize("cap", ["flux-dev", "flux-schnell", "krea-2-os"])
def test_a_megapixel_model_offers_a_custom_size_its_cost_function_prices(cap):
    """Copilot review on #15: fal takes {width, height} wherever it takes the presets, and a megapixel rule prices it."""
    jsonschema = pytest.importorskip("jsonschema")
    prop = SCHEMAS[cap]["input_schema"]["properties"]["image_size"]
    schema = {"type": "object", "properties": {"image_size": prop}}
    size = MODELS[cap]["size"]
    for value in ("square_hd", {"width": 1024, "height": 1024}):
        jsonschema.validate({"image_size": value}, schema)
    small = sv.request_cost(size, {"image_size": {"width": 1024, "height": 1024}})
    large = sv.request_cost(size, {"image_size": {"width": 2048, "height": 2048}})
    assert small[2] is None and large[2] is None and large[0] > small[0]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"image_size": "auto"}, schema)


def test_a_model_whose_cost_ignores_image_size_keeps_the_presets_only():
    for cap in ("ideogram-v45", "cosmos-3-image", "recraft-v4"):
        prop = SCHEMAS[cap]["input_schema"]["properties"]["image_size"]
        assert "anyOf" not in prop and prop["enum"], cap


def test_custom_image_size_is_offered_only_where_fals_openapi_shows_it_with_fals_bounds():
    """Re-review of #15: the object form comes from fal's per-model OpenAPI (inputs/fal-custom-image-size.json);
    instant-id (fal-ai/instant-character) publishes none, so it keeps the presets only."""
    evidence = json.loads(bs.FAL_CUSTOM.read_text())["caps"]
    offered = {c for c, r in SCHEMAS.items()
               if "anyOf" in ((r.get("input_schema") or {}).get("properties") or {}).get("image_size", {})}
    assert offered <= set(evidence)
    assert offered == {"flux-dev", "flux-schnell", "flux-2-lora", "flux-flex", "ideogram-v4", "krea-2-lora",
                       "krea-2-os", "qwen-2512-lora", "qwen-image-3-t2i", "qwen-image-3-edit"}
    assert "anyOf" not in SCHEMAS["instant-id"]["input_schema"]["properties"]["image_size"]
    for cap in offered:
        obj = SCHEMAS[cap]["input_schema"]["properties"]["image_size"]["anyOf"][1]
        assert obj["properties"]["width"] == {"type": "integer", "minimum": 1, "maximum": 14142}, cap
        assert obj["properties"]["height"] == {"type": "integer", "minimum": 1, "maximum": 14142}, cap
        assert MODELS[cap]["model_id"] == evidence[cap]["endpoint"], cap


def test_one_image_caps_refuse_two_not_run_below_cost():
    """Never underpay hosts: the table prices one image, so the schema bounds num_images at 1 (policy COUNT_BOUND)."""
    assert set(bs.COUNT_BOUND) == {
        "qwen-image-3-t2i", "qwen-image-3-edit", "cosmos-3-image", "flux-pro", "gpt-image", "gpt-image-edit",
        "grok-image-2", "grok-image-2-edit", "grok-imagine-edit", "grok-imagine-quality", "ideogram-v45",
        "ideogram-v45-edit", "kontext-edit", "mai-image-2.5", "nano-banana", "seedream-5-lite",
        "nano-banana-3", "nano-banana-3-edit"}
    assert set(bs.COUNT_BOUND.values()) == {1}
    # flux-dev and flux-schnell are priced up to 4 images and stay unbounded.
    for cap in ("flux-dev", "flux-schnell"):
        assert "maximum" not in SCHEMAS[cap]["input_schema"]["properties"]["num_images"], cap
    for cap in bs.COUNT_BOUND:
        count = SCHEMAS[cap]["input_schema"]["properties"]["num_images"]
        assert count["maximum"] == 1 and count["default"] == 1, cap


def test_every_custom_size_cap_keeps_fals_per_side_bound():
    """fal's 4 MP total refuses an oversize shape; a 2048 per-side cap would also refuse 2560x1440 and 4096x1024."""
    for cap in ("qwen-image-3-t2i", "qwen-image-3-edit"):
        obj = SCHEMAS[cap]["input_schema"]["properties"]["image_size"]["anyOf"][1]
        assert obj["properties"]["width"]["maximum"] == obj["properties"]["height"]["maximum"] == 14142, cap


# ---- what every cap says it is (LPA-855 M1 review) ----

import caps as caps_mod  # noqa: E402
import check_quotes as cq  # noqa: E402

ROWS = json.loads(caps_mod.CAPS.read_text())["caps"]


def test_every_active_cap_has_an_output_kind_and_every_metered_cap_a_unit_kind():
    assert SCHEMAS
    for cap, row in SCHEMAS.items():
        if row.get("status") != "active":
            continue
        assert row.get("output_kind") in caps_mod.OUTPUT_KINDS, f"{cap}: output_kind {row.get('output_kind')!r}"
        if cap in ROWS and "cost" in ROWS[cap]:
            assert row.get("unit_kind"), f"{cap}: a metered cap has no unit_kind"
    tools = {t["name"] for t in TOOLS if t.get("kind", "tool") == "tool"}
    assert all(SCHEMAS[t]["unit_kind"] == "call" and SCHEMAS[t]["output_kind"] for t in tools)
    assert SCHEMAS["ffprobe-info"]["output_kind"] == "text" and SCHEMAS["ffmpeg-last-frame"]["output_kind"] == "image"


def test_a_tool_without_an_output_kind_stops_the_build():
    tool_input = json.loads((HERE / "inputs" / "tool-input-schemas.json").read_text())
    tools = [{"name": "ffmpeg-new", "kind": "tool"}]
    tool_input["caps"]["ffmpeg-new"] = {"fields": {}}
    with pytest.raises(SystemExit, match="no output kind"):
        bs.build({"models": {}}, {"caps": {}}, tool_input, tools)


def test_webp_requires_a_video_url_alias():
    jsonschema = pytest.importorskip("jsonschema")
    schema = SCHEMAS["ffmpeg-webp"]["input_schema"]
    validator = jsonschema.Draft202012Validator(schema)
    assert not validator.is_valid({"loop": 3})
    for alias in ("source_url", "video_url", "url"):
        assert not validator.is_valid({alias: "  "})
        assert validator.is_valid({alias: "https://example.com/video.mp4", "loop": 3})


def test_unit_kind_is_the_unit_quote_bills_in():
    """An exception cap is quoted at its flat price (/quote how: "listed"): unit_kind "call". A size-priced cap
    publishes its cost row's unit."""
    tables = cq.load_tables()
    listed = 0
    for cap in SDK_MODELS:
        row = ROWS[cap]
        if "cost" not in row or row.get("status") == "retired":
            continue  # a retired cap is not quoted
        flat = (tables["sized"].get(cap) or {"size": {"exception": True}})["size"].get("exception")
        if flat:
            listed += 1
            q = cq.local_quote({"capability": cap}, tables)
            # an exception cap the release marks offered:false is refused before payment, else quoted flat
            assert q["how"] == "listed" if q["offered"] else q["reason"] == "not_offered", cap
            assert SCHEMAS[cap]["unit_kind"] == "call", cap
        else:
            assert SCHEMAS[cap]["unit_kind"] == row["cost"]["unit"], cap
    assert listed >= 5  # seed-audio, gemini-text, wan-vace-outpaint, ...
    for cap in ("seed-audio", "gemini-text", "wan-vace-outpaint"):
        assert SCHEMAS[cap]["unit_kind"] == "call"


def test_the_lora_flag_reaches_schemas_json():
    flagged = {c for c, r in ROWS.items() if r.get("lora")}
    assert flagged and {c for c, r in SCHEMAS.items() if r.get("lora")} == flagged


def test_the_guards_refusals_are_in_the_schema_so_the_agent_refuses_before_charge():
    """LPA-850 S38c: fal-app's guard refused a 4,620-byte nano-banana-3 prompt after payment (paid_no_work). The
    schema now carries every guard refusal: a request it accepts is one the guard runs (fal-app test
    test_every_guarded_cap_schema_refuses_what_its_guard_refuses checks the agreement)."""
    jsonschema = pytest.importorskip("jsonschema")
    for cap in ("nano-banana-3", "nano-banana-3-edit"):
        schema = SCHEMAS[cap]["input_schema"]
        props = schema["properties"]
        assert props["prompt"]["maxLength"] == 4000 and props["system_prompt"]["maxLength"] == 0, cap
        assert props["num_images"]["enum"] == [1], cap
        for name in ("video_url", "pdf_url"):
            assert props[name] == {"type": "string", "maxLength": 0}, (cap, name)
        jsonschema.validate({"prompt": "x" * 4000}, schema)
        jsonschema.validate({"prompt": "字" * 4000}, schema)  # characters, not bytes
        jsonschema.validate({"prompt": "p", "num_images": 1.0}, schema)  # an integer to JSON Schema; the guard runs it
        for bad in ({"prompt": "x" * 4001}, {"prompt": "p", "system_prompt": "s"}, {"prompt": "p", "num_images": 2},
                    {"prompt": "p", "video_url": "https://v"}, {"prompt": "p", "pdf_url": "https://d"},
                    {"prompt": 123}, {"prompt": ["x"]}, {"prompt": "p", "num_images": 1.5}):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(bad, schema)
    edit = SCHEMAS["nano-banana-3-edit"]["input_schema"]["properties"]
    assert edit["image_urls"]["maxItems"] == 4 and edit["mask_url"] == {"type": "string", "maxLength": 0}
    for cap in ("happywan-edit", "happywan-extend", "happywan-ref2v"):
        assert SCHEMAS[cap]["input_schema"]["properties"]["reference_video_urls"]["maxItems"] == 0, cap


def test_a_guard_rule_without_a_schema_rule_stops_the_build():
    with pytest.raises(SystemExit, match="no schema rule"):
        bs.apply_guard("x", {"max_audio_seconds": 5}, {"prompt": {}})
    with pytest.raises(SystemExit, match="does not list"):
        bs.apply_guard("x", {"max_text_chars": {"params": ["prompt"], "max": 10}}, {})
    props = {"prompt": {"maxLength": 50}, "image_urls": {"type": "array", "maxItems": 2}}
    bs.apply_guard("x", {"max_text_chars": {"params": ["prompt"], "max": 100},
                         "max_items": {"params": ["image_urls"], "max": 4}}, props)
    assert props["prompt"]["maxLength"] == 50 and props["image_urls"]["maxItems"] == 2  # only ever tightens


def test_image_to_video_caps_require_their_image():
    """A plan for an image-to-video model with no image is refused at plan time (REQUIRED_EXTRA), not priced and run."""
    assert bs.REQUIRED_EXTRA == {"kling-45-i2v": ("start_image_url",), "happywan-i2v": ("start_image_url",)}
    for cap, names in bs.REQUIRED_EXTRA.items():
        schema = SCHEMAS[cap]["input_schema"]
        for name in names:
            assert name in schema["required"], cap
            assert name in schema["properties"], cap
        # fal's own required inputs are kept.
        for name in FAL_INPUT["caps"][cap].get("required") or []:
            assert name in schema["required"], cap


def test_a_required_extra_naming_an_unknown_field_stops_the_build(monkeypatch):
    monkeypatch.setattr(bs, "REQUIRED_EXTRA", {"kling-45-i2v": ("no_such_field",)})
    models = {"models": {"kling-45-i2v": MODELS["kling-45-i2v"]}}
    with pytest.raises(SystemExit, match="no_such_field"):
        bs.build(models, FAL_INPUT, {"caps": {}}, [])


def test_no_live_array_of_objects_hides_its_item_fields():
    """A planner can only fill an object it can see (pixverse-v7-ref2v image_references; Kling multi_prompt)."""
    bare = []
    for cap, row in SCHEMAS.items():
        if row.get("status") == "retired" or cap not in FAL_INPUT["caps"]:  # tools describe their own inputs
            continue
        for name, prop in (row.get("input_schema") or {}).get("properties", {}).items():
            items = prop.get("items") or {}
            if items.get("type") == "object" and prop.get("maxItems") != 0 and not items.get("properties"):
                bare.append(f"{cap}.{name}")
    assert not bare, f"arrays of objects without their fields (run add_cap.py --refresh-object-items): {bare}"


def test_pixverse_v7_references_are_objects_with_a_url():
    props = SCHEMAS["pixverse-v7-ref2v"]["input_schema"]["properties"]
    items = props["image_references"]["items"]
    assert items["required"] == ["image_url"] and set(items["properties"]) == {"image_url", "ref_name"}
    assert props["video_references"]["maxItems"] == 0  # the guard still refuses reference videos
