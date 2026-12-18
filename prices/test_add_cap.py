"""add_cap.py writes a cap's schema in the generators' shape and a valid caps.json row (LPA-855). Offline."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import add_cap  # noqa: E402
import caps  # noqa: E402

OPENAPI = {
    "components": {
        "schemas": {
            "Output": {"properties": {"video": {}, "seed": {}}},
            "ImageToVideoInput": {
                "required": ["prompt", "image_url"],
                "properties": {
                    "prompt": {"type": "string", "maxLength": 2500},
                    "image_url": {"type": "string"},
                    "duration": {"enum": ["5", "10"], "default": "5"},
                    "resolution": {"anyOf": [{"enum": ["720p", "1080p"]}, {"type": "null"}], "default": "720p"},
                    "reference_urls": {"anyOf": [{"type": "array", "items": {"type": "string"}, "maxItems": 4},
                                                 {"type": "null"}]},
                    "loras": {"type": "array", "items": {"$ref": "#/components/schemas/Lora"}, "default": []},
                },
            },
        }
    }
}


def test_prune_keeps_what_the_generators_read_in_their_order():
    out = add_cap.prune(OPENAPI, "fal-ai/x/image-to-video")
    assert out == {
        "endpoint": "fal-ai/x/image-to-video",
        "required": ["image_url", "prompt"],
        "fields": {
            "duration": {"enum": ["5", "10"], "default": "5"},
            "image_url": {},
            "loras": {"default": [], "type": "array", "items": "object"},
            "prompt": {"maxLength": 2500},
            "reference_urls": {"type": "array", "items": "string", "maxItems": 4},
            "resolution": {"enum": ["720p", "1080p"], "default": "720p"},
        },
    }


def test_an_array_of_objects_keeps_its_item_fields():
    """pixverse-v7-ref2v: fal refuses plain URLs in image_references (422); the planner needs {image_url, ref_name}."""
    doc = {"components": {"schemas": {
        "ReferenceToVideoInput": {"properties": {
            "prompt": {"type": "string"},
            "image_references": {"type": "array", "maxItems": 30,
                                 "items": {"$ref": "#/components/schemas/ImageReferenceV7"}},
        }},
        "ImageReferenceV7": {"required": ["image_url"], "properties": {
            "image_url": {"type": "string", "description": "URL of the reference image"},
            "ref_name": {"anyOf": [{"type": "string"}, {"type": "null"}],
                         "description": "A unique name.  Use @ref_name in the prompt " + "x" * 300},
            "angles": {"type": "array", "items": {"type": "string"}},
            "mask": {"$ref": "#/components/schemas/Mask"},
        }},
    }}}
    items = add_cap.prune(doc, "pixverse/v7/reference-to-video")["fields"]["image_references"]["items"]
    assert items["type"] == "object" and items["required"] == ["image_url"]
    props = items["properties"]
    assert props["image_url"] == {"type": "string", "description": "URL of the reference image"}
    assert props["ref_name"]["type"] == "string"  # the null alternative is dropped
    assert props["ref_name"]["description"].startswith("A unique name. Use @ref_name")  # whitespace folded
    assert len(props["ref_name"]["description"]) == add_cap.ITEM_DESCRIPTION_MAX
    assert props["angles"] == {"type": "array", "items": {"type": "string"}}  # strict consumers need items
    assert props["mask"] == {"type": "object"}


def test_prune_refuses_a_document_without_an_input_schema():
    with pytest.raises(SystemExit):
        add_cap.prune({"components": {"schemas": {"Output": {"properties": {"url": {}}}}}}, "fal-ai/x")


def _args(**kw):
    base = dict(cap="x-i2v", endpoint="fal-ai/x", output_kind="video", modality="i2v", capacity=2, unit="second",
                unit_usd=0.1, min_quantity=1, default_quantity=5, unpriced=None, min_request=None,
                name="X · Image to video", provider="X Labs", version=None)
    return argparse.Namespace(**{**base, **kw})


def test_a_priced_row_holds_cost_only_and_passes_the_rules():
    r = add_cap.row(_args())
    assert r["cost"]["unit_usd"] == 0.1 and r["cost"]["default_per_call_usd"] == 0.5
    assert "margin_pct" not in r["cost"]
    doc = json.loads(caps.CAPS.read_text())
    doc["caps"]["x-i2v"] = r
    assert caps.problems(doc["caps"]) == []


def test_an_unpriced_row_has_no_cost():
    r = add_cap.row(_args(unpriced="no list price yet"))
    assert r["unpriced"] == "no list price yet" and "cost" not in r


# ---- main(): everything is validated before anything is written ----



@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """caps.json and the schema inputs copied to tmp, fal's OpenAPI faked: main() runs without network or side effects."""
    caps_copy, input_copy = tmp_path / "caps.json", tmp_path / "fal-input-schemas.json"
    caps_copy.write_text(caps.CAPS.read_text())
    input_copy.write_text(add_cap.FAL_INPUT.read_text())
    monkeypatch.setattr(caps, "CAPS", caps_copy)
    monkeypatch.setattr(add_cap, "FAL_INPUT", input_copy)
    monkeypatch.setattr(add_cap, "fetch_openapi", lambda endpoint: OPENAPI)
    return caps_copy, input_copy


def _run(sandbox, *argv):
    """(exit code or message, whether caps.json or the schema inputs changed)."""
    caps_copy, input_copy = sandbox
    before = (caps_copy.read_text(), input_copy.read_text())
    try:
        code = add_cap.main(list(argv))
    except SystemExit as exc:
        code = exc.code
    return code, (caps_copy.read_text(), input_copy.read_text()) != before


PRICED = ["x-i2v", "fal-ai/new/x", "--output-kind", "video", "--modality", "i2v", "--name", "X · Image to video",
          "--provider", "X Labs", "--unit", "second", "--unit-usd", "0.1"]


def test_a_duration_enum_sets_the_smallest_job_and_a_min_request(sandbox):
    code, changed = _run(sandbox, *PRICED)
    assert code == 0 and changed
    cost = json.loads(sandbox[0].read_text())["caps"]["x-i2v"]["cost"]
    # duration ["5", "10"] at $0.1/s: the smallest real job is 5 s = $0.50, not 1 s
    assert cost["min_quantity"] == 5 and cost["min_request"] == {"duration": 5}
    assert cost["per_call_usd"] == 0.5 and cost["default_quantity"] == 5 and cost["default_per_call_usd"] == 0.5


def test_an_explicit_min_quantity_below_the_smallest_duration_choice_is_refused(sandbox, capsys):
    code, changed = _run(sandbox, *PRICED, "--min-quantity", "1")
    err = capsys.readouterr().err
    # duration ["5", "10"]: a 1 s minimum would write $0.10 as the base price instead of $0.50
    assert code == 2 and not changed and "below the smallest duration" in err


def test_an_explicit_min_quantity_at_or_above_the_smallest_duration_choice_is_accepted(sandbox):
    code, changed = _run(sandbox, *PRICED, "--min-quantity", "5")
    assert code == 0 and changed
    assert json.loads(sandbox[0].read_text())["caps"]["x-i2v"]["cost"]["per_call_usd"] == 0.5


def test_a_per_unit_cap_without_duration_choices_needs_a_min_quantity(sandbox, capsys, monkeypatch):
    doc = {"components": {"schemas": {"AInput": {"properties": {"prompt": {}, "seed": {}}}}}}
    monkeypatch.setattr(add_cap, "fetch_openapi", lambda endpoint: doc)
    code, changed = _run(sandbox, *PRICED)
    assert code == 2 and not changed and "--min-quantity is required" in capsys.readouterr().err
    code, changed = _run(sandbox, *PRICED, "--min-quantity", "3")
    assert code == 0 and json.loads(sandbox[0].read_text())["caps"]["x-i2v"]["cost"]["min_quantity"] == 3


def test_a_multi_quantity_cap_needs_no_ladder_and_names_the_placement_step(sandbox, capsys):
    """LPA-819 v5: every offered cap's apps are placed by place_rungs.py, so no hand-written ladder is needed."""
    code, changed = _run(sandbox, *PRICED)
    assert code == 0 and changed and "place_rungs.py" in capsys.readouterr().out


@pytest.mark.parametrize("extra, message", [
    (["--unit-usd", "nan"], "finite number above 0"),
    (["--unit-usd", "inf"], "finite number above 0"),
    (["--unit-usd", "0"], "finite number above 0"),
    (["--unit-usd", "-0.1"], "finite number above 0"),
    (["--min-quantity", "0"], "finite number above 0"),
    (["--min-quantity", "5", "--default-quantity", "2"], "below --min-quantity"),
    (["--unpriced", "no list price yet"], "contradict"),
])
def test_a_bad_price_or_quantity_is_refused_and_nothing_is_written(sandbox, capsys, extra, message):
    code, changed = _run(sandbox, *PRICED, *extra)  # a repeated option: argparse keeps the last
    assert code == 2 and not changed and message in capsys.readouterr().err


def test_a_missing_price_is_refused(sandbox, capsys):
    code, changed = _run(sandbox, "x-i2v", "fal-ai/new/x", "--output-kind", "video", "--modality", "i2v", "--name", "X · Image to video", "--provider", "X Labs")
    assert code == 2 and not changed and "--unit and --unit-usd" in capsys.readouterr().err


def test_a_cap_without_a_name_or_provider_is_refused(sandbox, capsys):
    code, changed = _run(sandbox, "x-i2v", "fal-ai/new/x", "--output-kind", "video", "--modality", "i2v",
                         "--unit", "second", "--unit-usd", "0.1")
    assert code == 2 and not changed and "--name and --provider are required" in capsys.readouterr().err


def test_a_new_row_carries_its_display_block(sandbox):
    code, _ = _run(sandbox, *PRICED, "--version", "1")
    row = json.loads(sandbox[0].read_text())["caps"]["x-i2v"]
    assert code == 0 and row["display"] == {"name": "X · Image to video", "provider": "X Labs", "version": "1"}
    assert "X · Image" in sandbox[0].read_text()  # written as UTF-8, not escaped


def test_a_duplicate_name_is_refused(sandbox, capsys):
    code, changed = _run(sandbox, "flux-dev", *PRICED[1:])
    assert code == 2 and not changed and "already in caps.json" in capsys.readouterr().err


def test_an_endpoint_another_cap_uses_is_refused(sandbox, capsys):
    taken = json.loads(sandbox[0].read_text())["caps"]["flux-dev"]["fal"]["model_id"]
    code, changed = _run(sandbox, "x-i2v", taken, *PRICED[2:])
    err = capsys.readouterr().err
    assert code == 2 and not changed and "already used by flux-dev" in err


def test_an_unpriced_cap_needs_no_quantities(sandbox):
    code, changed = _run(sandbox, "x-i2v", "fal-ai/new/x", "--output-kind", "video", "--modality", "i2v",
                         "--name", "X · Image to video", "--provider", "X Labs", "--unpriced", "no list price yet")
    assert code == 0 and changed
    assert "cost" not in json.loads(sandbox[0].read_text())["caps"]["x-i2v"]


# ---- prune picks the schema the POST names ----

def test_prune_prefers_the_schema_the_post_request_body_names():
    doc = json.loads(json.dumps(OPENAPI))
    doc["components"]["schemas"]["AnotherInput"] = {"properties": {"a": {}, "b": {}}}
    doc["paths"] = {"/fal-ai/x": {"post": {"requestBody": {"content": {"application/json": {
        "schema": {"$ref": "#/components/schemas/AnotherInput"}}}}}}}
    assert set(add_cap.prune(doc, "fal-ai/x")["fields"]) == {"a", "b"}
    assert "duration" in add_cap.prune(OPENAPI, "fal-ai/x")["fields"]  # no paths: the old rule


def test_refresh_schema_refuses_an_endpoint_that_is_not_the_caps(sandbox, capsys):
    have = json.loads(sandbox[0].read_text())["caps"]["flux-dev"]["fal"]["model_id"]
    code, changed = _run(sandbox, "flux-dev", "fal-ai/someone/else", "--refresh-schema")
    assert code == 2 and not changed and f"runs on {have}" in capsys.readouterr().err
    code, changed = _run(sandbox, "flux-dev", have, "--refresh-schema")
    assert code == 0 and changed  # the schema is rewritten (the fake OpenAPI differs from the stored one)
