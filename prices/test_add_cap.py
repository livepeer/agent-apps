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


def test_prune_refuses_a_document_without_an_input_schema():
    with pytest.raises(SystemExit):
        add_cap.prune({"components": {"schemas": {"Output": {"properties": {"url": {}}}}}}, "fal-ai/x")


def _args(**kw):
    base = dict(cap="x-i2v", endpoint="fal-ai/x", output_kind="video", modality="i2v", capacity=2, unit="second",
                unit_usd=0.1, min_quantity=1, default_quantity=5, unpriced=None)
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
