"""check_quotes.py (LPA-850 scorecard): the offline costs and the online comparison, with no network.

Run:  python -m pytest prices/test_check_quotes.py -q
"""
import io
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import check_quotes as cq  # noqa: E402
import size_variants as sv  # noqa: E402

SAMPLE = json.loads((HERE / "inputs" / "scorecard-sample.json").read_text())
TABLES = cq.load_tables()


def _rows(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_offline_prints_every_item_and_passes_on_the_committed_sample():
    out = io.StringIO()
    assert cq.main(["--offline", "--sample", str(HERE / "inputs" / "scorecard-sample.json")]) == 0
    assert cq.run(SAMPLE, TABLES, None, out=out) == 0
    rows = _rows(out.getvalue())
    assert len(rows) == len(SAMPLE["items"]) and all(r["result"] == "ok" for r in rows)
    assert "offline: %d items, 0 failed" % len(rows) in out.getvalue()


def test_the_sample_covers_the_scorecard_set():
    caps = {i["capability"] for i in SAMPLE["items"]}
    for cap in ("flux-3-image-t2i", "flux-3-image-edit", "grok-imagine-lite-i2v", "ideogram-v45",
                "h3-max-extend", "qwen-image-3-t2i", "sonilo-t2m", "minimax-h3-t2v",
                "ltx-q-t2v", "flux-schnell", "chatterbox-tts", "ffmpeg-trim", "happywan-prime-t2v",
                "pixverse-v7-t2v", "muse-video-2-v2v", "veed-lipsync-v2", "seed3d-3-i3d"):
        assert cap in caps, cap
    negatives = [(i["capability"], json.dumps(i["params"], sort_keys=True)) for i in SAMPLE["items"]
                 if i.get("expect") == "unoffered" and not i.get("note", "").startswith("not offered")]
    assert len(negatives) == 5  # tiers fal offers and the table does not rate
    not_offered = {i["capability"] for i in SAMPLE["items"]
                   if i.get("expect") == "unoffered" and i.get("note", "").startswith("not offered")}
    assert not_offered == {c for c, e in TABLES["sized"].items() if e.get("offered") is False}
    assert len(SAMPLE["items"]) > 300  # generated from the whole table
    custom = [i for i in SAMPLE["items"] if isinstance(i["params"].get("image_size"), dict)
              and TABLES["sized"][i["capability"]]["size"]["rule"]["kind"] != "megapixels"]  # a tier's custom size
    assert {i["capability"] for i in custom} == {"qwen-image-3-t2i", "qwen-image-3-edit"}
    assert all(cq.local_quote(i, TABLES)["offered"] for i in custom)  # the table rates a custom size
    for item in SAMPLE["items"]:
        tier = (((TABLES["sized"].get(item["capability"]) or {}).get("size") or {}).get("cost") or {}).get("tier")
        sent = item["params"].get(tier["param"]) if tier else None
        if tier and item.get("expect") != "unoffered" and not isinstance(sent, dict):
            if sent is None:
                assert tier.get("absent"), item  # an omitted size is sent only where the table rates it
            else:
                assert sent in tier["rates"], item  # every tiered item is at a rated tier
    for cap in ("flux-3-image-t2i", "flux-3-image-edit", "grok-imagine-lite-i2v", "ideogram-v45",
                "h3-max-extend", "qwen-image-3-t2i"):
        tier = TABLES["sized"][cap]["size"]["cost"]["tier"]
        sent = {i["params"][tier["param"]] for i in SAMPLE["items"]
                if i["capability"] == cap and i.get("expect") != "unoffered"
                and not isinstance(i["params"].get(tier["param"]), dict | None)}
        assert sent == set(tier["rates"]), cap  # each rated tier once


def test_the_local_cost_is_the_sdk_size_cost():
    """fal_arguments, inject_defaults, request_cost(limits=False): what sdk-service `_size_cost` runs."""
    item = {"capability": "minimax-h3-t2v", "params": {"prompt": "p", "duration": 6, "resolution": "768P"}}
    entry = TABLES["sized"]["minimax-h3-t2v"]
    args = sv.inject_defaults(entry["size"], sv.fal_arguments(entry, item["params"]))
    want = sv.request_cost(entry["size"], args, limits=False)[0]
    got = cq.local_quote(item, TABLES)
    assert got["offered"] and got["cost_usd"] == want and got["how"] == "read" and got["tier"] == "768P"


def test_an_unmeasured_input_is_offered_at_its_bound_and_a_measured_one_is_priced():
    """sdk-service /quote (simple-infra lpa-819/quote-chained-bound): an input it cannot measure at plan time (a
    placeholder, or one left out by a chained step) is offered at its bound, a plan-time estimate; dispatch still
    refuses it unmeasured (D3, payment). A measured one is priced; one longer than max is refused."""
    entry = {"price": 0.1, "size": {"rule": {"kind": "input", "inputs": ["audio_url"], "input_unit": "seconds"},
                                    "cost": {"unit_usd": 0.01}, "defaults": {}, "max": 60}}
    tables = {"sized": {"m": entry}, "listed": {"m": 0.1}}
    for params in ({"audio_url": "https://x/a.mp3"}, {"audio_url": "$s1"}, {}):
        got = cq.local_quote({"capability": "m", "params": params}, tables)
        assert got["offered"] and (got["how"], got["plan_estimate"]) == ("bound", True), params
        assert got["cost_usd"] == pytest.approx(0.6) and got["quantity"] == 60, params
    got = cq.local_quote({"capability": "m", "params": {"audio_url": "https://x/a.mp3"},
                          "measured": {"audio_url": 12.0}}, tables)
    assert got["offered"] and got["how"] == "measured" and got["cost_usd"] == pytest.approx(0.12)
    got = cq.local_quote({"capability": "m", "params": {"audio_url": "https://x/a.mp3"},
                          "measured": {"audio_url": 61.0}}, tables)
    assert got == {"capability": "m", "offered": False, "reason": "size_above_max"}


def test_media_replaces_placeholders_and_prices_the_items_it_sizes():
    media = cq.parse_media(["video=https://real/v.mp4@6.5"])
    assert media == {cq.MEDIA["video"]: ("https://real/v.mp4", 6.5)}
    sample = cq.with_media(SAMPLE, TABLES, media)
    edit = [i for i in sample["items"] if i["capability"] == "happywan-edit"]
    assert edit and all(i["params"]["video_url"] == "https://real/v.mp4" and i["measured"] == {"video_url": 6.5}
                        and "expect" not in i for i in edit)
    assert all(cq.local_quote(i, TABLES)["offered"] for i in edit)
    with pytest.raises(SystemExit):
        cq.parse_media(["film=https://x@1"])


def test_unknown_and_listed_capabilities():
    assert cq.local_quote({"capability": "no-such", "params": {}}, TABLES)["reason"] == "unknown_capability"
    listed = cq.local_quote({"capability": "ffmpeg-concat", "params": {}}, TABLES)
    assert listed["how"] == "listed"  # a listed-price item (no size row) keeps its listed price
    seed = cq.local_quote({"capability": "seed-audio", "params": {}}, TABLES)
    assert seed == {"capability": "seed-audio", "offered": False, "reason": "not_offered",
                    "why": TABLES["sized"]["seed-audio"]["offered_why"]}  # the release refuses it (offered:false)


def _remote(local, **change):
    return {**{k: v for k, v in local.items() if k != "detail"}, **change}


def test_online_fails_on_a_cost_difference_and_on_offered_mismatches():
    items = SAMPLE["items"]
    remote = [_remote(cq.local_quote(i, TABLES)) for i in items]
    assert cq.run(SAMPLE, TABLES, remote, out=io.StringIO()) == 0

    first = next(n for n, i in enumerate(items) if cq.local_quote(i, TABLES).get("how") == "read")
    bad = list(remote)
    bad[first] = _remote(remote[first], cost_usd=remote[first]["cost_usd"] + 2e-6)
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, bad, out=out) == 1 and "FAIL" in out.getvalue()

    bad = list(remote)
    bad[first] = {"capability": items[first]["capability"], "offered": False, "reason": "tier_unpriced"}
    assert cq.run(SAMPLE, TABLES, bad, out=io.StringIO()) == 1

    negative = next(n for n, i in enumerate(items) if i.get("expect") == "unoffered")
    bad = list(remote)
    bad[negative] = {"capability": items[negative]["capability"], "offered": True, "cost_usd": 0.05, "how": "read"}
    assert cq.run(SAMPLE, TABLES, bad, out=io.StringIO()) == 1


def test_a_listed_price_difference_warns_unless_strict():
    items = SAMPLE["items"]
    remote = [_remote(cq.local_quote(i, TABLES)) for i in items]
    tool = next(n for n, i in enumerate(items) if i["capability"] == "ffmpeg-trim")
    remote[tool] = _remote(remote[tool], cost_usd=1.0)
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, remote, out=out) == 0 and "WARN" in out.getvalue()
    assert cq.run(SAMPLE, TABLES, remote, strict_listed=True, out=io.StringIO()) == 1


def test_a_retired_cap_is_quoted_as_retired_with_its_replacement():
    for cap, replacement in (("tripo-mv3d", "meshy-v7-mv3d"), ("flux-vto", "fashn-tryon"), ("flux-3-t2v", "kling-o3-t2v"),
                             ("inworld-tts", "grok-tts"), ("cosmos-3-i2v", "pixverse-v7-i2v"),
                             ("ltx-q-extend", "h3-max-extend")):
        got = cq.local_quote({"capability": cap, "params": {}}, TABLES)
        assert got == {"capability": cap, "offered": False, "reason": "retired", "replacement": replacement}
        assert not TABLES["retired"] or TABLES["retired"][cap] == replacement


def test_a_retired_cap_is_found_by_its_stripped_name_and_omits_a_missing_replacement():
    got = cq.local_quote({"capability": " tripo-mv3d ", "params": {}}, TABLES)
    assert got == {"capability": " tripo-mv3d ", "offered": False, "reason": "retired", "replacement": "meshy-v7-mv3d"}
    # fal withdrew Mirelo SFX 1.6 (2026-12-15) and no live cap makes sound effects: retired with no replacement
    for cap in ("mirelo-sfx", "mirelo-sfx-extend", "mirelo-sfx-inpaint", "mirelo-sfx-v2v", "sfx"):
        got = cq.local_quote({"capability": cap, "params": {}}, TABLES)
        assert got == {"capability": cap, "offered": False, "reason": "retired"}


def test_a_stale_sample_fails_offline():
    stale = {"items": [{"capability": "flux-3-image-edit", "params": {"prompt": "p", "resolution": "4k"}}]}
    assert cq.run(stale, TABLES, None, out=io.StringIO()) == 1


def test_the_committed_sample_is_what_the_table_generates():
    assert cq.main(["--generate-sample", "--check"]) == 0, "run prices/check_quotes.py --generate-sample"


def test_the_generated_sample_covers_every_model_tier_and_rung():
    items = SAMPLE["items"]
    caps = {i["capability"] for i in items}
    # a retired cap is not sold: it has no item (the SDK answers retired and names its replacement)
    assert set(json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]) - set(TABLES["retired"]) <= caps
    assert not set(TABLES["retired"]) & caps
    unreached = set()
    for cap, entry in TABLES["sized"].items():
        if cap in TABLES["retired"]:
            continue  # not sold: no item
        size = entry["size"]
        tier = (size.get("cost") or {}).get("tier")
        if tier:
            sent = {i["params"].get(tier["param"]) for i in items if i["capability"] == cap
                    and (i.get("expect") is None or i.get("unmeasured")) and not isinstance(i["params"].get(tier["param"]), dict)}
            assert {str(v).lower() for v in tier["rates"]} <= {str(v).lower() for v in sent}, cap
        if cq._laddered(size):  # not sized by an input's length (the quote bounds those)
            rungs = {i["note"].rsplit(" ", 1)[-1] for i in items if i["capability"] == cap and "rung" in i["note"]}
            offer = (size.get("cost") or {}).get("offer")
            if offer:  # the sample is at list rates; a rung only an offer-priced job reaches (happywan-prime 480p 2 s
                # at $0.068 until 2027-01-14) is reached by that job while fal's offer lasts
                fal_schema = json.loads(cq.FAL_INPUT.read_text())["caps"].get(cap) or {}
                with sv.clock_at(offer["until_unix"] - 86400):
                    rungs |= {i["note"].rsplit(" ", 1)[-1]
                              for i in cq._rung_items(cap, entry, fal_schema, cq._base_params(fal_schema))}
            # every variant rung, and the base rung too. seedance-25-t2v/i2v/ref2v's base ($0.882019, a cost rounded
            # down) covered no request until LPA-819 v5 rounded it up to $0.882020 (ltx-25-t2v-fast: retired, M4).
            assert {name for name, _ in sv.ladder(cap, entry) if name != cap} <= rungs, cap
            unreached.update({cap} - rungs)
    assert unreached == set()


def _answers():
    return [_remote(cq.local_quote(i, TABLES)) for i in SAMPLE["items"]]


def test_online_a_missing_or_null_answer_fails():
    remote = _answers()
    remote[0] = None
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, remote, out=out) == 1 and "gave no answer" in out.getvalue()
    assert cq.run(SAMPLE, TABLES, _answers()[:-1], out=io.StringIO()) == 1


def test_a_different_tier_fails():
    remote = _answers()
    n = next(k for k, i in enumerate(SAMPLE["items"]) if cq.local_quote(i, TABLES).get("tier") == "768P")
    remote[n] = _remote(remote[n], tier="2K")
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, remote, out=out) == 1 and "tier" in out.getvalue()


def test_a_fal_listed_price_difference_fails_even_for_an_exception_model():
    # Every fal exception model is now retired or offered:false (E1), so the case is built: seed-audio, offered.
    import copy

    tables = copy.deepcopy(TABLES)
    tables["sized"]["seed-audio"].pop("offered", None)
    sample = {"items": [{"capability": "seed-audio", "params": {}}]}
    local = cq.local_quote(sample["items"][0], tables)
    assert local["how"] == "listed"
    assert cq.run(sample, tables, [_remote(local, cost_usd=local["cost_usd"] + 0.01)], out=io.StringIO()) == 1

def test_an_unmeasurable_input_must_be_quoted_at_its_bound_as_a_plan_estimate():
    """The sample's placeholder inputs cannot be probed: the SDK must offer them at the bound with plan_estimate
    (a chained plan is not refused, run 5 U3). Refusing it, or quoting it without the flag, fails."""
    unmeasured = [i for i in SAMPLE["items"] if i.get("unmeasured")]
    assert len(unmeasured) >= 18
    item = unmeasured[0]
    local = cq.local_quote(item, TABLES)
    assert local["offered"] and local["how"] == "bound" and local["plan_estimate"] is True
    assert cq.compare(item, local, _remote(local), strict_listed=False) == ([], [])
    refused = {"capability": item["capability"], "offered": False, "reason": "size_unknown"}
    assert cq.compare(item, local, refused, strict_listed=False)[0]
    unflagged = {k: v for k, v in _remote(local).items() if k != "plan_estimate"}
    assert cq.compare(item, local, unflagged, strict_listed=False)[0]
    for item in unmeasured:  # every one: the charge covers the bound, within the host-pay rule
        q = cq.local_quote(item, TABLES)
        assert q["offered"] and q["cost_usd"] - 1e-9 <= q["charge_usd"], (item["capability"], q)


def test_a_measured_item_still_compares_its_tier():
    """Copilot review on #15: the resolution tier is read from the params, not measured."""
    sample = {"items": [{"capability": "h3-max-extend", "measured": {"video_url": 4.0},
                         "params": {"prompt": "p", "video_url": "https://x/a.mp4", "resolution": "768P"}}]}
    local = cq.local_quote(sample["items"][0], TABLES)
    assert local["how"] == "measured" and local["tier"] == "768P"
    assert cq.run(sample, TABLES, [_remote(local)], out=io.StringIO()) == 0
    out = io.StringIO()
    assert cq.run(sample, TABLES, [_remote(local, tier="1080P")], out=out) == 1 and "tier" in out.getvalue()


def test_a_measured_untiered_item_fails_when_the_sdk_invents_a_tier():
    sample = {"items": [{"capability": "lipsync", "measured": {"video_url": 4.0, "audio_url": 4.0},
                         "params": {"video_url": "https://x/a.mp4", "audio_url": "https://x/a.mp3"}}]}
    local = cq.local_quote(sample["items"][0], TABLES)
    assert local["offered"] and local["tier"] is None
    assert cq.run(sample, TABLES, [_remote(local)], out=io.StringIO()) == 0
    assert cq.run(sample, TABLES, [_remote(local, tier="720p")], out=io.StringIO()) == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_sdk_cost_fails(bad):
    items = SAMPLE["items"]
    remote = [_remote(cq.local_quote(i, TABLES)) for i in items]
    n = next(k for k, i in enumerate(items) if cq.local_quote(i, TABLES).get("how") == "read")
    remote[n] = _remote(remote[n], cost_usd=bad)
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, remote, out=out) == 1


def test_a_capability_with_no_listed_price_is_refused_not_quoted_at_zero():
    tables = {"sized": {}, "listed": {"fal-free": 0.0, "tool-free": 0.0, "tool-ok": 0.01}, "fal": {"fal-free"}}
    for cap in ("fal-free", "tool-free"):
        assert cq.local_quote({"capability": cap}, tables) == {"capability": cap, "offered": False, "reason": "unpriced"}
    assert cq.local_quote({"capability": "tool-ok"}, tables)["offered"]
    # whisper-word has no listed price and the release marks it offered:false: refused as not_offered, like sdk-service
    assert cq.local_quote({"capability": "whisper-word", "params": {}}, TABLES)["reason"] == "not_offered"


def test_three_lora_trainers_are_retired_because_fals_endpoints_are_gone():
    """LPA-855 M4 (D9): fal answers 404 for these trainers, so they are retired (not sold, no sample item)."""
    for cap in ("qwen-2512-lora-training", "wan-22-i2v-lora-training", "wan-22-t2v-lora-training"):
        got = cq.local_quote({"capability": cap, "params": {}}, TABLES)
        assert not got["offered"], cap
        assert cap in TABLES["retired"], cap
        assert not any(i["capability"] == cap for i in SAMPLE["items"]), cap


def test_an_expect_refused_item_passes_only_when_the_sdk_refuses():
    item = {"capability": "whisper-word", "params": {}, "expect": "refused"}
    local = cq.local_quote(item, TABLES)
    assert cq.compare(item, local, None, strict_listed=False) == ([], [])
    refused = {"capability": item["capability"], "offered": False, "reason": "unpriced"}
    assert cq.compare(item, local, refused, strict_listed=False)[0] == []
    quoted = {"capability": item["capability"], "offered": True, "cost_usd": 0.0, "how": "listed"}
    assert cq.compare(item, local, quoted, strict_listed=False)[0]


def test_the_sample_marks_every_unpriced_cap_refused():
    not_offered = {c for c, e in TABLES["sized"].items() if e.get("offered") is False}
    unpriced = {c for c, p in TABLES["listed"].items() if not p > 0} - set(TABLES["retired"]) - not_offered
    assert unpriced == set()  # LPA-855 M4 retired the trainers and wizper; whisper-word is offered:false (E1)
    marked = {i["capability"] for i in SAMPLE["items"] if i.get("expect") == "refused" and not i.get("unmeasured")}
    assert marked == unpriced


AGENT_SAMPLE_PATH = HERE / "inputs" / "scorecard-sample-agent.json"
AGENT_SAMPLE = json.loads(AGENT_SAMPLE_PATH.read_text())


def test_the_agent_sample_has_30_items_that_check_offline_cleanly():
    items = AGENT_SAMPLE["items"]
    assert len(items) == 30
    out = io.StringIO()
    assert cq.run(AGENT_SAMPLE, TABLES, None, out=out) == 0, out.getvalue()
    schemas = json.loads((HERE.parent / "prices" / "schemas.json").read_text())["caps"]
    assert all(i["capability"] in schemas for i in items)
    quotes = [cq.local_quote(i, TABLES) for i in items]
    assert all(q["offered"] for q in quotes)
    caps_used = {i["capability"] for i in items}
    assert {"flux-3-image-t2i", "flux-3-image-edit", "ideogram-v45", "h3-max-extend", "qwen-image-3-t2i", "ltx-q-t2v",
            "sonilo-t2m", "minimax-h3-t2v", "ffmpeg-concat", "ffmpeg-trim"} <= caps_used
    assert {"pixverse-v7-t2v", "grok-imagine-lite-i2v"} <= caps_used  # grok-imagine-lite-t2v retired 2026-12-17
    assert sorted(i["params"]["duration"] for i in items if i["capability"] == "sonilo-t2m") == [10, 30, 60]
    assert sorted(i["params"]["duration"] for i in items if i["capability"] == "minimax-h3-t2v") == [6, 10]
    assert any(isinstance(i["params"].get("image_size"), dict) for i in items)  # a custom qwen size
    assert any(q["cost_usd"] < 0.0001 for q in quotes)
    for cap in ("flux-3-image-t2i", "flux-3-image-edit", "ideogram-v45", "h3-max-extend", "qwen-image-3-t2i"):
        tiers = {str(next(v for k, v in i["params"].items() if k in ("resolution", "quality", "image_size")))
                 for i in items if i["capability"] == cap}
        assert len(tiers) >= 2, cap


# --- charge_usd and app (the app the route picks under the stack's SIZE_VARIANTS) -------------------------------

PROD_LIST = HERE / "inputs" / "prod-size-variants.txt"  # agent-fleet:sizeVariants of simple-infra Pulumi.prod.yaml


def _quote(cap, params, tables=TABLES):
    return cq.local_quote({"capability": cap, "params": params}, tables)


def _fields(q):
    return (q["app"], q["charge_usd"])


def br_rule_ok(got: dict) -> bool:
    """The host-pay rule: the app's price is at most max(1.25 x the cost, the cost + $0.02)."""
    return got["charge_usd"] <= max(1.25 * got["cost_usd"], got["cost_usd"] + 0.02) + 1e-9


def test_charge_and_app_of_the_three_pr_examples():
    p = "storyboard/fal-"
    got = _quote("minimax-h3-t2v", {"prompt": "p", "resolution": "2K", "duration": 5})
    assert got["cost_usd"] == pytest.approx(0.65)
    # The host-pay rule (2026-12-16): the 2K 6 s rung serves it at 1.2x its cost (was the $1.95 top app, 3x)
    assert _fields(got) == (p + "minimax-h3-t2v--2k6s", 0.78)
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 8})
    # was the $2.80 4k8s app, then the $1.40 4K 4 s app (1.17x); the shared $1.21 app is cheaper and within the rule
    # (LPA-819 d2, ladder-design.md section 4: veo-t2v 720p 8 s); the 2026-12-17 placement gives it back its own
    # phase-1 8 s rung; the final 2026-12-17 placement spends that slot elsewhere, so the shared $1.21 app serves it
    assert got["cost_usd"] == 1.2 and _fields(got) == ("storyboard/falpay-c121", 1.21)
    assert 1.21 <= br.rule_bound(1.2)
    got = _quote("seedance-25-i2v", {"prompt": "p", "image_url": "u", "resolution": "480p", "duration": 4})
    # fal's token rule at the largest 480p output (aspect "auto"): 992 x 432 x 4 s x 24 / 1024 tokens at $0.0214/1k
    # (LPA-819 fal-billing eval; the flat $0.2205/s it replaces was 2.6% above)
    assert got["cost_usd"] == pytest.approx(0.8597664, abs=1e-6)
    # 2026-12-17 placement: the shared $0.97 app (1.13x, within the rule); its own 480p 4 s rung went to busier jobs
    assert _fields(got) == ("storyboard/falpay-c97", 0.97) and br_rule_ok(got)
    assert "charge_expected_usd" not in got and "app_max" not in got


def test_the_charge_is_the_cheapest_covering_app():
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 6})
    assert _fields(got) == ("storyboard/fal-veo-t2v", 0.9)  # the base app is its cheapest covering app


def test_a_missing_duration_is_priced_at_the_default_length():
    """LPA-819 v5, no `auto`: fal's default duration is `auto`; the release's default is 5 s, so a request without
    a duration is priced (and rendered) at 5 s, not bounded at the longest job."""
    for cap, params, cost in (("seedance-25-t2v", {"prompt": "p", "resolution": "720p"}, 2.325765375),
                              ("seedance-25-t2v", {"prompt": "p", "resolution": "480p"}, 1.074708)):
        got = _quote(cap, params)
        assert got["offered"] and got["quantity"] == 5 and got["how"] != "bound", cap
        assert got["cost_usd"] == pytest.approx(cost, abs=1e-6), (cap, params)
    got = _quote("seedance-25-t2v", {"prompt": "p", "resolution": "720p", "duration": "auto"})
    assert not got["offered"] or got["how"] == "bound"  # "auto" itself still has no length


def test_charge_below_cost_is_reported_not_asserted():
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, None, out=out) == 0
    line = next(l for l in out.getvalue().splitlines() if l.startswith("info: "))
    count = sum(1 for i in SAMPLE["items"] if (q := cq.local_quote(i, TABLES))["offered"]
                and q["charge_usd"] < q["cost_usd"] - 1e-9)
    assert line.startswith(f"info: {count} offered items have charge_usd below cost_usd")


def test_a_rung_below_the_base_app_wins_over_the_base_app():
    """simple-infra#1669: the cheapest covering app, not the base app because it covers the job."""
    got = _quote("seedance-25-i2v", {"prompt": "p", "image_url": "u", "resolution": "480p", "duration": 4})
    assert _fields(got)[1] < 1.07 and got["cost_usd"] <= _fields(got)[1]  # a cheaper covering app wins over the base
    # 3 s is below fal's shortest length (4 s): fal refuses it, so it has no price (LPA-819 v5 R2; it was sold on
    # the 4 s app at 1.33x its 3 s cost).
    got = _quote("seedance-25-i2v", {"prompt": "p", "image_url": "u", "resolution": "480p", "duration": 3})
    assert got["offered"] is False and got["detail"] == "size_below_min"


def test_a_model_outside_size_variants_charges_the_base_app():
    params = {"prompt": "p", "resolution": "2K", "duration": 5}
    tables = cq.load_tables(size_variants=cq.parse_size_variants("veo-t2v"))
    got = _quote("minimax-h3-t2v", params, tables)
    assert _fields(got) == ("storyboard/fal-minimax-h3-t2v", 0.36)  # not sized here: the base app, the base price
    assert got["cost_usd"] == pytest.approx(0.65)  # fal's cost does not depend on the stack's list
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 8}, tables)
    assert got["charge_usd"] == 1.21  # sized here: the shared $1.21 app (2026-12-17 placement)


def test_a_tool_charges_its_own_name_and_the_live_row_may_differ():
    got = _quote("ffmpeg-trim", {})
    assert got["app"] == "ffmpeg-trim"
    assert got["charge_usd"] == got["cost_usd"] == TABLES["listed"]["ffmpeg-trim"]
    item = {"capability": "ffmpeg-trim", "params": {}}
    live = {**got, "charge_usd": got["charge_usd"] * 2}  # the live host re-priced: cost stays the release's
    assert cq.compare(item, got, live, strict_listed=False, fal=TABLES["fal"])[0] == []
    assert cq.compare(item, got, live, strict_listed=False, fal=TABLES["fal"])[1]
    assert cq.compare(item, got, live, strict_listed=True, fal=TABLES["fal"])[0]
    wrong = {**got, "app": "ffmpeg-other"}
    assert cq.compare(item, got, wrong, strict_listed=False, fal=TABLES["fal"])[0]


def test_parse_size_variants(tmp_path):
    assert cq.parse_size_variants(None) is True and cq.parse_size_variants("all") is True
    assert cq.parse_size_variants("a, b") == {"a", "b"}
    listing = tmp_path / "list.txt"
    listing.write_text("a\nb\n")
    assert cq.parse_size_variants(f"@{listing}") == {"a", "b"}
    assert len(cq.parse_size_variants(f"@{PROD_LIST}")) == 18


@pytest.mark.parametrize("selection", ["all", f"@{PROD_LIST}"])
def test_offline_passes_on_every_item_under_all_and_the_prod_list(selection):
    out = io.StringIO()
    tables = cq.load_tables(size_variants=cq.parse_size_variants(selection))
    assert cq.run(SAMPLE, tables, None, out=out) == 0, out.getvalue()
    assert "offline: %d items, 0 failed" % len(SAMPLE["items"]) in out.getvalue()
    assert cq.main(["--offline", "--size-variants", selection]) == 0
    rows = _rows(out.getvalue())
    assert all(r["local"]["charge_usd"] > 0 and r["local"]["app"] for r in rows if r["local"]["offered"])
    if selection != "all":  # outside the list: base app, at the base price
        outside = [r for r in rows if r["local"]["offered"] and r["capability"] in TABLES["sized"]
                   and r["capability"] not in cq.parse_size_variants(selection)]
        assert outside and all(r["local"]["app"] == f"storyboard/fal-{r['capability']}" for r in outside)


def test_online_fails_without_the_charge_and_app_or_on_a_difference():
    items = SAMPLE["items"]
    n = next(k for k, i in enumerate(items) if i["capability"] == "veo-t2v"
             and cq.local_quote(i, TABLES)["app"] != "storyboard/fal-veo-t2v")
    remote = _answers()
    charge = remote[n]["charge_usd"]
    for change in ({"charge_usd": None}, {"charge_usd": float("nan")}, {"charge_usd": charge + 2e-6},
                   {"app": None}, {"app": "storyboard/fal-veo-t2v"}, {"app_max": remote[n]["app"]},
                   {"charge_expected_usd": charge}):  # the old fields no longer exist
        bad = list(remote)
        bad[n] = _remote(remote[n], **change)
        assert cq.run(SAMPLE, TABLES, bad, out=io.StringIO()) == 1, change
    for field in ("charge_usd", "app"):
        bad = list(remote)
        bad[n] = {k: v for k, v in remote[n].items() if k != field}
        out = io.StringIO()
        assert cq.run(SAMPLE, TABLES, bad, out=out) == 1 and field in out.getvalue()
    assert cq.run(SAMPLE, TABLES, remote, out=io.StringIO()) == 0


def test_quote_tier_mirrors_the_sdk_for_a_non_scalar_value():
    """sdk-service `_quote_tier`: a dict (qwen-image-3's `image_size={width,height}`) or a bool reads as no tier."""
    size = {"cost": {"tier": {"param": "image_size", "rates": {"square": 0.1}}}}
    assert cq.quote_tier(size, {"image_size": {"width": 1024, "height": 768}}) is None
    assert cq.quote_tier(size, {"image_size": True}) is None
    assert cq.quote_tier(size, {}) is None
    assert cq.quote_tier({"cost": {}}, {"image_size": "square"}) is None
    assert cq.quote_tier(size, {"image_size": "other"}) == "other"
    assert cq.quote_tier(size, {"image_size": 3}) == "3"


def test_quote_tier_maps_to_the_rates_key_case():
    size = {"cost": {"tier": {"param": "resolution", "rates": {"768P": 0.1, "1080P": 0.2}}}}
    assert cq.quote_tier(size, {"resolution": "768p"}) == "768P"
    assert cq.quote_tier(size, {"resolution": " 1080p "}) == "1080P"
    assert cq.quote_tier(size, {"resolution": "480p"}) == "480p"


@pytest.mark.parametrize("cap,params,measured,chained", [
    ("ltx-q-a2v", {"prompt": "p"}, None, "audio_url"),
    ("veed-lipsync-v2", {"video_url": "https://x/v.mp4"}, {"video_url": 3.0}, "audio_url"),
    ("lipsync", {"prompt": "p", "video_url": "https://x/v.mp4", "sync_mode": "loop"}, {"video_url": 3.0}, "audio_url"),
    ("sonilo-v2m", {"prompt": "p", "duration": 5}, None, "video_url"),
])
def test_a_partly_chained_item_is_planned_at_its_bound_not_at_the_cost_read_from_the_rest(cap, params, measured,
                                                                                          chained):
    """Review of simple-infra#1678 (finding 1/2): an input left out while the rule still reads a size from the other
    params is planned at its bound (same predicate as sdk-service): never below the job with that input at max."""
    item = {"capability": cap, "params": params, **({"measured": measured} if measured else {})}
    q = cq.local_quote(item, TABLES)
    assert q["offered"] and (q["how"], q["plan_estimate"]) == ("bound", True), q
    entry = TABLES["sized"][cap]
    real = {**sv.fal_arguments({k: entry.get(k) for k in cq.CATALOG_ARGS}, params), chained: "https://x/real"}
    args = sv.inject_defaults(entry["size"], real)
    limit = sv.tier_limit(entry["size"], args)
    for frac in (0.25, 0.5, 1.0):
        lengths = {**(measured or {}), chained: limit * frac}
        cost, _, why = sv.request_cost(entry["size"], args, lengths, limits=False)
        assert why is None and cost <= q["cost_usd"] + 1e-9, (cap, frac, cost, q)


@pytest.mark.parametrize("audio", [{}, {"audio_url": "https://x/a.mp3"}])
def test_partial_quote_checks_a_measured_input_against_its_limit(audio):
    cap = "veed-lipsync-v2"
    item = {"capability": cap, "params": {"video_url": "https://x/v.mp4", **audio}, "measured": {"video_url": 60}}
    quote = cq.local_quote(item, TABLES)
    assert quote["offered"] and quote["plan_estimate"]
    item["measured"]["video_url"] = 70
    assert cq.local_quote(item, TABLES) == {"capability": cap, "offered": False, "reason": "size_above_max"}
