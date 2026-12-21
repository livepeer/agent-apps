"""Validation and model settings from caps.json."""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import caps  # noqa: E402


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
    doc["caps"]["new-cap"] = {"display": {"name": "New · Text to image", "provider": "P"}, "output_kind": "image", "modality": "t2i", "status": "active",
                              "fal": {"model_id": "fal-ai/new", "capacity": 1}}
    models = caps.split(doc)[0]["models"]
    assert models["new-cap"] == {"model_id": "fal-ai/new", "capacity": 1}


def _doc():
    return json.loads(caps.CAPS.read_text())


def test_every_row_is_valid():
    assert caps.problems(_doc()["caps"]) == []


def test_a_retired_cap_gets_no_runner_and_names_an_active_replacement():
    doc = _doc()
    old, new = "flux-dev", "flux-schnell"
    doc["caps"][old].update(status="retired", replacement=new)
    models = caps.split(doc)[0]["models"]
    assert models[old]["capacity"] == 0
    assert models[new]["capacity"] == doc["caps"][new]["fal"]["capacity"]


@pytest.mark.parametrize(
    "change, message",
    [
        ({"status": "retired", "replacement": None}, "replacement must name an active cap"),
        ({"status": "retired", "replacement": "no-such-cap"}, "replacement must name an active cap"),
        ({"replacement": "flux-schnell"}, "only a retired cap has a replacement"),
        ({"status": "gone"}, "status must be one of"),
        ({"output_kind": "picture"}, "output_kind must be one of"),
        ({"modality": ""}, "modality must be a nonempty string"),
        ({"fal": {"model_id": "fal-ai/flux/dev", "price": 1}}, "fal.price and fal.size are generated"),
        ({"fal": {"model_id": "fal-ai/flux/dev", "size": {}}}, "fal.price and fal.size are generated"),
    ],
)
def test_a_bad_row_is_refused(change, message):
    doc = _doc()
    doc["caps"]["flux-dev"].update(change)
    with pytest.raises(ValueError, match=message):
        caps.split(doc)


def test_a_replacement_cannot_itself_be_retired():
    doc = _doc()
    doc["caps"]["flux-schnell"].update(status="retired", replacement="flux-dev")
    doc["caps"]["flux-dev"].update(status="retired", replacement="flux-schnell")
    with pytest.raises(ValueError, match="replacement must name an active cap"):
        caps.split(doc)


def test_a_replacement_must_make_the_same_kind():
    doc = _doc()
    doc["caps"]["flux-dev"].update(status="retired", replacement="ltx-q-t2v")  # active, but video
    with pytest.raises(ValueError, match="replacement ltx-q-t2v makes video, not image"):
        caps.split(doc)


def test_lora_is_a_flag_not_a_modality():
    rows = _doc()["caps"]
    assert not [c for c, r in rows.items() if r["modality"] == "lora"] or all(r["output_kind"] == "image" for c, r in rows.items() if r["modality"] == "lora")
    flagged = {c for c, r in rows.items() if r.get("lora")}
    assert flagged >= {"wan-22-i2v-lora", "wan-22-t2v-lora", "ltx-q-i2v-lora", "ltx-q-t2v-lora", "ltx-q-a2v-lora",
                       "ltx-q-ref2v-lora", "ltx-q-hdr-lora"}
    assert all(r["output_kind"] == "video" and r["modality"] != "lora" for c, r in rows.items() if c in flagged)
    assert rows["whisper-word"]["modality"] == "asr"
    doc = _doc()
    doc["caps"]["flux-dev"]["lora"] = False
    with pytest.raises(ValueError, match="lora, when present, must be true"):
        caps.split(doc)


def test_an_active_cap_needs_a_display_name_and_provider():
    caps_ = _doc()["caps"]
    row = next(r for r in caps_.values() if r["status"] == "active")
    for display, message in ((None, "give it a display block"),
                             ({"name": "X"}, "nonempty provider"),
                             ({"name": " ", "provider": "P"}, "nonempty name"),
                             ({"name": "X", "provider": "P", "logo": "x"}, "unknown fields logo"),
                             ({"name": "X", "provider": "P", "version": ""}, "display.version")):
        bad = {k: v for k, v in row.items() if k != "display"}
        if display is not None:
            bad["display"] = display
        assert any(message in p for p in caps.problems({**caps_, "bad": bad})), message


def test_active_seedance_caps_run_eight_per_host():
    """Prod refused Seedance jobs at 4 per host on 2026-12-19 (model_at_capacity) while the fal account had 12
    requests open across both hosts. fal queues, not refuses, above the account limit, so 8 per host stays a
    spend and queue-wait ceiling, not an error source. Every active Seedance sibling carries the same value."""
    models = caps.split(_doc())[0]["models"]
    active = {c: m["capacity"] for c, m in models.items() if c.startswith("seedance-") and m["capacity"]}
    assert set(active) == {f"seedance-{v}-{m}" for v in ("25", "26") for m in ("t2v", "i2v", "ref2v")}
    assert set(active.values()) == {8}
