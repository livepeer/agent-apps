"""caps.json is the one edited file: the inputs it writes are what the repo holds (LPA-855 M1)."""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import caps  # noqa: E402


def test_inputs_are_written_from_caps_json():
    assert caps.main(["--check"]) == 0


def test_import_reproduces_caps_json():
    """The inputs and caps.json hold the same facts: importing them again changes nothing."""
    assert caps.import_caps() == json.loads(caps.CAPS.read_text())


def test_every_cap_has_a_fal_app():
    rows = json.loads(caps.CAPS.read_text())["caps"]
    assert rows and all(row["fal"].get("model_id") for row in rows.values())


def test_a_cap_cannot_be_both_priced_and_unpriced():
    doc = json.loads(caps.CAPS.read_text())
    cap = next(c for c, r in doc["caps"].items() if "cost" in r)
    doc["caps"][cap]["unpriced"] = "x"
    with pytest.raises(ValueError, match="both cost and unpriced"):
        caps.split(doc)


def test_a_new_cap_reaches_the_app_list():
    doc = json.loads(caps.CAPS.read_text())
    doc["caps"]["new-cap"] = {"fal": {"model_id": "fal-ai/new", "capacity": 1}}
    models = json.loads(caps.split(doc)[caps.MODELS])["models"]
    assert models["new-cap"] == {"model_id": "fal-ai/new", "capacity": 1}
