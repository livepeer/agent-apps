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
    for cap in ("flux-3-image-t2i", "flux-3-image-edit", "grok-imagine-lite-t2v", "ideogram-v45",
                "ideogram-v45-edit", "h3-max-extend", "qwen-image-3-t2i", "sonilo-t2m", "minimax-h3-t2v",
                "ltx-q-t2v", "flux-schnell", "chatterbox-tts", "ffmpeg-trim"):
        assert cap in caps, cap
    negatives = [(i["capability"], json.dumps(i["params"], sort_keys=True)) for i in SAMPLE["items"]
                 if i.get("expect") == "unoffered"]
    assert len(negatives) == 5
    assert len(SAMPLE["items"]) > 300  # generated from the whole table
    custom = [i for i in SAMPLE["items"] if isinstance(i["params"].get("image_size"), dict)]
    assert {i["capability"] for i in custom} == {"qwen-image-3-t2i", "qwen-image-3-edit"}
    assert all(cq.local_quote(i, TABLES)["offered"] for i in custom)  # the table rates a custom size
    for item in SAMPLE["items"]:
        tier = (((TABLES["sized"].get(item["capability"]) or {}).get("size") or {}).get("cost") or {}).get("tier")
        if tier and item.get("expect") != "unoffered" and not isinstance(item["params"].get(tier["param"]), dict):
            assert item["params"][tier["param"]] in tier["rates"], item  # every tiered item is at a rated tier
    for cap in ("flux-3-image-t2i", "flux-3-image-edit", "grok-imagine-lite-t2v", "ideogram-v45",
                "ideogram-v45-edit", "h3-max-extend", "qwen-image-3-t2i"):
        tier = TABLES["sized"][cap]["size"]["cost"]["tier"]
        sent = {i["params"][tier["param"]] for i in SAMPLE["items"]
                if i["capability"] == cap and i.get("expect") != "unoffered"
                and not isinstance(i["params"][tier["param"]], dict)}
        assert sent == set(tier["rates"]), cap  # each rated tier once


def test_the_local_cost_is_the_sdk_size_cost():
    """fal_arguments, inject_defaults, request_cost(limits=False): what sdk-service `_size_cost` runs."""
    item = {"capability": "minimax-h3-t2v", "params": {"prompt": "p", "duration": 6, "resolution": "768P"}}
    entry = TABLES["sized"]["minimax-h3-t2v"]
    args = sv.inject_defaults(entry["size"], sv.fal_arguments(entry, item["params"]))
    want = sv.request_cost(entry["size"], args, limits=False)[0]
    got = cq.local_quote(item, TABLES)
    assert got["offered"] and got["cost_usd"] == want and got["how"] == "read" and got["tier"] == "768P"


def test_an_unmeasured_input_length_is_priced_at_the_bound():
    entry = {"price": 0.1, "size": {"rule": {"kind": "input", "inputs": ["audio_url"], "input_unit": "seconds"},
                                    "cost": {"unit_usd": 0.01}, "defaults": {}, "max": 60}}
    tables = {"sized": {"m": entry}, "listed": {"m": 0.1}}
    got = cq.local_quote({"capability": "m", "params": {"audio_url": "https://x/a.mp3"}}, tables)
    assert got["how"] == "bound" and got["cost_usd"] == pytest.approx(0.6) and got["quantity"] == 60


def test_unknown_and_listed_capabilities():
    assert cq.local_quote({"capability": "no-such", "params": {}}, TABLES)["reason"] == "unknown_capability"
    seed = cq.local_quote({"capability": "seed-audio", "params": {}}, TABLES)
    assert seed["how"] == "listed"  # an exception model keeps its listed price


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


def test_a_stale_sample_fails_offline():
    stale = {"items": [{"capability": "flux-3-image-edit", "params": {"prompt": "p", "resolution": "4k"}}]}
    assert cq.run(stale, TABLES, None, out=io.StringIO()) == 1


def test_the_committed_sample_is_what_the_table_generates():
    assert cq.main(["--generate-sample", "--check"]) == 0, "run prices/check_quotes.py --generate-sample"


def test_the_generated_sample_covers_every_model_tier_and_rung():
    items = SAMPLE["items"]
    caps = {i["capability"] for i in items}
    assert set(json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]) <= caps
    unreached = set()
    for cap, entry in TABLES["sized"].items():
        size = entry["size"]
        tier = (size.get("cost") or {}).get("tier")
        if tier:
            sent = {i["params"].get(tier["param"]) for i in items if i["capability"] == cap and i.get("expect") is None
                    and not isinstance(i["params"].get(tier["param"]), dict)}
            assert {str(v).lower() for v in tier["rates"]} <= {str(v).lower() for v in sent}, cap
        if size.get("variants") and size["rule"]["kind"] != "input":
            rungs = {i["note"].rsplit(" ", 1)[-1] for i in items if i["capability"] == cap and "rung" in i["note"]}
            # every variant rung; the base rung too unless no request fal accepts lands on it. ltx-25-t2v-fast: its
            # shortest duration, 720p 6 s, costs more than the base price. seedance-25-t2v/i2v/ref2v: 480p 4 s costs
            # $0.8820190476 and the base price is rounded to $0.882019 (pre-existing in simple-infra; a follow-up).
            assert {name for name, _ in sv.ladder(cap, entry) if name != cap} <= rungs, cap
            unreached.update({cap} - rungs)
    assert unreached == {"ltx-25-t2v-fast", "seedance-25-i2v", "seedance-25-t2v", "seedance-25-ref2v"}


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
    remote = _answers()
    n = next(k for k, i in enumerate(SAMPLE["items"]) if i["capability"] == "seed-audio")
    remote[n] = _remote(remote[n], cost_usd=remote[n]["cost_usd"] + 0.01)
    assert cq.run(SAMPLE, TABLES, remote, out=io.StringIO()) == 1


def test_measured_by_the_sdk_but_bounded_here_is_not_comparable_and_does_not_fail():
    remote = _answers()
    n = next(k for k, i in enumerate(SAMPLE["items"]) if cq.local_quote(i, TABLES).get("how") == "bound")
    remote[n] = _remote(remote[n], how="measured", cost_usd=0.001)
    out = io.StringIO()
    assert cq.run(SAMPLE, TABLES, remote, out=out) == 0 and "measured, not comparable" in out.getvalue()


def test_a_measured_item_still_compares_its_tier():
    """Copilot review on #15: the resolution tier is read from the params, not measured."""
    sample = {"items": [{"capability": "h3-max-recast",
                         "params": {"prompt": "p", "video_url": "https://x/a.mp4", "resolution": "768P"}}]}
    local = cq.local_quote(sample["items"][0], TABLES)
    assert local["how"] == "bound" and local["tier"] == "768P"
    same = [_remote(local, how="measured", cost_usd=0.01)]
    out = io.StringIO()
    assert cq.run(sample, TABLES, same, out=out) == 0 and "measured, not comparable" in out.getvalue()
    other = [_remote(local, how="measured", cost_usd=0.01, tier="1080P")]
    out = io.StringIO()
    assert cq.run(sample, TABLES, other, out=out) == 1 and "tier" in out.getvalue()


def test_a_measured_untiered_item_fails_when_the_sdk_invents_a_tier():
    sample = {"items": [{"capability": "lipsync", "params": {"video_url": "https://x/a.mp4", "audio_url": "https://x/a.mp3"}}]}
    local = cq.local_quote(sample["items"][0], TABLES)
    assert local["how"] == "bound" and local["tier"] is None
    assert cq.run(sample, TABLES, [_remote(local, how="measured", cost_usd=0.5)], out=io.StringIO()) == 0
    assert cq.run(sample, TABLES, [_remote(local, how="measured", cost_usd=0.5, tier="720p")], out=io.StringIO()) == 1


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
    assert cq.local_quote({"capability": "flux-2-lora-training", "params": {}}, TABLES)["reason"] == "unpriced"


def test_three_lora_trainers_are_offered_at_their_listed_price():
    listed = {"qwen-2512-lora-training": 1.9, "wan-22-i2v-lora-training": 2.0, "wan-22-t2v-lora-training": 1.6}
    for cap, price in listed.items():
        got = cq.local_quote({"capability": cap, "params": {}}, TABLES)
        assert got["offered"] and got["cost_usd"] == got["charge_usd"] == got["charge_expected_usd"] == price, cap
        assert got["app"] == got["app_max"] == f"storyboard/fal-{cap}"
        assert any(i["capability"] == cap and i.get("expect") is None for i in SAMPLE["items"]), cap


def test_an_expect_refused_item_passes_only_when_the_sdk_refuses():
    item = {"capability": "flux-2-lora-training", "params": {}, "expect": "refused"}
    local = cq.local_quote(item, TABLES)
    assert cq.compare(item, local, None, strict_listed=False) == ([], [])
    refused = {"capability": item["capability"], "offered": False, "reason": "unpriced"}
    assert cq.compare(item, local, refused, strict_listed=False)[0] == []
    quoted = {"capability": item["capability"], "offered": True, "cost_usd": 0.0, "how": "listed"}
    assert cq.compare(item, local, quoted, strict_listed=False)[0]


def test_the_sample_marks_every_unpriced_cap_refused():
    unpriced = {c for c, p in TABLES["listed"].items() if not p > 0}
    assert unpriced == {"flux-2-lora-training", "flux-portrait-lora-training"}  # above MAX_APP_USD
    marked = {i["capability"] for i in SAMPLE["items"] if i.get("expect") == "refused"}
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
    assert {"grok-imagine-lite-t2v", "grok-imagine-lite-i2v"} & caps_used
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
    return (q["charge_expected_usd"], q["app"], q["charge_usd"], q["app_max"])


def test_expected_and_ceiling_of_the_three_pr_examples():
    p = "storyboard/fal-"
    got = _quote("minimax-h3-t2v", {"prompt": "p", "resolution": "2K", "duration": 5})
    assert got["cost_usd"] == pytest.approx(0.65)
    assert _fields(got) == (1.95, p + "minimax-h3-t2v--2k15s", 1.95, p + "minimax-h3-t2v--2k15s")  # one app covers
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 8})
    assert got["cost_usd"] == 1.2 and _fields(got) == (2.8, p + "veo-t2v--4k8s", 2.8, p + "veo-t2v--4k8s")
    got = _quote("seedance-25-i2v", {"prompt": "p", "image_url": "u", "resolution": "480p", "duration": 4})
    assert got["cost_usd"] == pytest.approx(0.882019, abs=1e-6)
    # the cheapest covering app is expected; dispatch may fall back up to the dearest covering app
    assert _fields(got) == (1.102524, p + "seedance-25-i2v--5s", 4.189591, p + "seedance-25-i2v--480p19s")


def test_the_ceiling_is_the_dearest_covering_app_and_never_below_the_expected_charge():
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 6})
    assert _fields(got) == (0.9, "storyboard/fal-veo-t2v--6s", 2.8, "storyboard/fal-veo-t2v--4k8s")
    for item in SAMPLE["items"]:
        q = cq.local_quote(item, TABLES)
        if q["offered"]:
            assert q["charge_usd"] >= q["charge_expected_usd"] - 1e-9, item["capability"]


def test_a_job_the_base_app_covers_charges_the_base_app():
    got = _quote("seedance-25-i2v", {"prompt": "p", "image_url": "u", "resolution": "480p", "duration": 3})
    base = "storyboard/fal-seedance-25-i2v"
    assert _fields(got) == (0.882019, base, 0.882019, base) and got["cost_usd"] < 0.882019


def test_a_model_outside_size_variants_charges_the_base_app():
    params = {"prompt": "p", "resolution": "2K", "duration": 5}
    tables = cq.load_tables(size_variants=cq.parse_size_variants("veo-t2v"))
    got = _quote("minimax-h3-t2v", params, tables)
    base = "storyboard/fal-minimax-h3-t2v"  # not sized here: expected, ceiling and base price all equal
    assert _fields(got) == (0.06, base, 0.06, base)
    assert got["cost_usd"] == pytest.approx(0.65)  # fal's cost does not depend on the stack's list
    got = _quote("veo-t2v", {"prompt": "p", "resolution": "720p", "duration": 8}, tables)
    assert (got["charge_expected_usd"], got["charge_usd"]) == (2.8, 2.8)


def test_a_tool_charges_its_own_name_and_the_live_row_may_differ():
    got = _quote("ffmpeg-trim", {})
    assert got["app"] == got["app_max"] == "ffmpeg-trim"
    assert got["charge_usd"] == got["charge_expected_usd"] == got["cost_usd"] == TABLES["listed"]["ffmpeg-trim"]
    item = {"capability": "ffmpeg-trim", "params": {}}
    live = {**got, "charge_usd": got["charge_usd"] * 2, "charge_expected_usd": got["charge_usd"] * 2}  # the live host re-priced: cost stays the release's
    assert cq.compare(item, got, live, strict_listed=False, fal=TABLES["fal"])[0] == []
    assert cq.compare(item, got, live, strict_listed=False, fal=TABLES["fal"])[1]
    assert cq.compare(item, got, live, strict_listed=True, fal=TABLES["fal"])[0]
    for field in ("app", "app_max"):
        wrong = {**got, field: "ffmpeg-other"}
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
    assert "offline: 323 items, 0 failed" in out.getvalue()
    assert cq.main(["--offline", "--size-variants", selection]) == 0
    rows = _rows(out.getvalue())
    assert all(r["local"]["charge_usd"] > 0 and r["local"]["charge_expected_usd"] > 0 and r["local"]["app"]
               and r["local"]["app_max"] for r in rows if r["local"]["offered"])
    if selection != "all":  # outside the list: base app, at the base price
        outside = [r for r in rows if r["local"]["offered"] and r["capability"] in TABLES["sized"]
                   and r["capability"] not in cq.parse_size_variants(selection)]
        assert outside and all(r["local"]["app"] == f"storyboard/fal-{r['capability']}" for r in outside)


def test_online_fails_without_the_charges_and_apps_or_on_a_difference():
    items = SAMPLE["items"]
    n = next(k for k, i in enumerate(items) if i["capability"] == "veo-t2v"
             and cq.local_quote(i, TABLES)["app"] != cq.local_quote(i, TABLES)["app_max"])
    remote = _answers()
    ceiling, expected = remote[n]["charge_usd"], remote[n]["charge_expected_usd"]
    for change in ({"charge_usd": None}, {"charge_usd": float("nan")}, {"charge_usd": ceiling + 2e-6},
                   {"charge_expected_usd": None}, {"charge_expected_usd": expected + 2e-6},
                   {"app": None}, {"app": remote[n]["app_max"]}, {"app_max": None}, {"app_max": remote[n]["app"]}):
        bad = list(remote)
        bad[n] = _remote(remote[n], **change)
        assert cq.run(SAMPLE, TABLES, bad, out=io.StringIO()) == 1, change
    for field in ("charge_usd", "charge_expected_usd", "app", "app_max"):
        bad = list(remote)
        bad[n] = {k: v for k, v in remote[n].items() if k != field}
        out = io.StringIO()
        assert cq.run(SAMPLE, TABLES, bad, out=out) == 1 and field in out.getvalue()
    assert cq.run(SAMPLE, TABLES, remote, out=io.StringIO()) == 0


def test_the_asr_caps_are_priced_per_audio_second_with_a_half_cent_minimum():
    """LPA-850 ASR rule (unpriced-capabilities.ts:64-94): compute rate x RTF 1.0 per audio second, at least $0.005."""
    for cap, rate in (("wizper", 0.00111), ("whisper-word", 0.0008)):
        got = cq.local_quote({"capability": cap, "params": {"audio_url": "https://x/a.mp3"}}, TABLES)
        assert got["how"] == "bound" and got["quantity"] == 3600  # the length is measured online; here bounded
        assert got["cost_usd"] == pytest.approx(rate * 3600)
        assert got["app"] == got["app_max"] == f"storyboard/fal-{cap}"
        size = TABLES["sized"][cap]["size"]
        short = sv.request_cost(size, {"audio_url": "u"}, {"audio_url": 1.0})[0]  # a 1 s clip pays the minimum
        assert short == pytest.approx(0.005, abs=1e-4) and short >= 0.005
        assert sv.request_cost(size, {"audio_url": "u"}, {"audio_url": 60.0})[0] == pytest.approx(60 * rate)
