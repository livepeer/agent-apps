"""model_cards.json: one card per sold cap, the facts prod's "new models" Discord thread posts."""

import json
import pathlib

import build_model_cards as bmc

HERE = pathlib.Path(__file__).resolve().parent
CAPS = json.loads((HERE.parent / "caps.json").read_text())["caps"]
CARDS = json.loads((HERE / "model_cards.json").read_text())


def test_model_cards_json_is_what_build_model_cards_generates():
    assert bmc.main(["--check"]) == 0, "run prices/build_model_cards.py"


def test_every_sold_cap_has_a_card_and_nothing_else_does():
    sold = {c for c, r in CAPS.items() if r["status"] == "active" and "cost" in r and not r["fal"].get("managed_only")}
    assert CARDS["schema"] == "livepeer.model-card/v1"
    assert set(CARDS["cards"]) == sold


def test_every_card_names_the_model_and_its_price():
    for cap, card in CARDS["cards"].items():
        assert card["id"] == cap and card["name"] and card["provider"], cap
        assert card["fal_url"] == f"https://fal.ai/models/{CAPS[cap]['fal']['model_id']}"
        assert card["cost"]["usd_per_unit"] and card["cost"]["min_job_usd"] > 0, cap


def test_a_video_card_holds_the_limits_we_sell():
    card = CARDS["cards"]["seedance-26-t2v"]
    assert card["name"] == "Seedance 2.6 · Text to video" and card["version"] == "2.6"
    assert card["duration_s"] == {"min": 4, "max": 30, "default": 5}
    assert card["resolutions"] == ["720p"]  # what we price and sell, not every tier fal lists
    assert card["audio"] is True and "9:16" in card["aspect_ratios"]


def test_a_reference_card_shows_the_item_shape_and_the_cheapest_job():
    card = CARDS["cards"]["pixverse-v7-ref2v"]
    refs = {r["field"]: r for r in card["references"]}
    assert refs["image_references"] == {"field": "image_references", "item_fields": ["image_url*", "ref_name"],
                                        "max_items": 30}
    assert "video_references" not in refs  # maxItems 0: listed by fal, refused by us
    assert card["cost"]["min_job_usd"] == 0.10656  # 3 s at 480p, the cheapest tier
    assert "pixverse-ref2v" in card["replaces"]


def test_cards_for_the_other_kinds():
    cards = CARDS["cards"]
    assert cards["eleven-v4-tts"]["max_chars"] == 5000 and "duration_s" not in cards["eleven-v4-tts"]
    assert cards["gpt-image"]["kind"] == "image" and cards["gpt-image"]["image_sizes"]
    assert cards["meshy-v7-i3d"]["required_inputs"] == ["image_url"]
    assert cards["gemini-text"]["kind"] == "text"


def test_a_card_leaves_out_what_the_schema_does_not_say():
    row = {"display": {"name": "X · Text to video", "provider": "P"}, "output_kind": "video", "modality": "t2v",
           "status": "active", "fal": {"model_id": "p/x"},
           "cost": {"unit": "call", "unit_usd": 0.5, "per_call_usd": 0.5}}
    card = bmc.card("x-t2v", row, {}, [])
    assert set(card) == {"id", "name", "provider", "kind", "fal_url", "required_inputs", "references", "cost",
                         "replaces"}
