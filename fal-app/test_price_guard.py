"""FAL_PRICE_GUARD (LPA-819 plan v5, design item 6): no host is paid less than fal charges.

With FAL_PRICE_GUARD=refuse every registration (the base app and each variant, on fleet and LCC hosts) refuses,
before fal is called, a request whose fal cost its price does not cover. `log` (the default) keeps today's behaviour.

Run:  python -m pytest fal-app/test_price_guard.py -q
"""
import asyncio
import json
import pathlib

import pytest

from test_fal_app import fal_app
from test_size_variants import Provider, _client

import size_variants as sv  # prices/size_variants.py, on the path through conftest.py

HERE = pathlib.Path(__file__).resolve().parent
MODELS = json.loads((HERE / "models.json").read_text())["models"]


@pytest.fixture
def refuse(monkeypatch):
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")


def _at(cap: str, price: float, *, fleet: bool = True) -> dict:
    """The base registration of `cap`, as a fleet (with_variants) or LCC (managed_variants) host builds it, paid
    `price`."""
    catalog = (fal_app.with_variants if fleet else fal_app.managed_variants)({cap: MODELS[cap]})
    return {**catalog[cap], "price": price}


# --- the flag ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw,mode", [("", "log"), ("log", "log"), ("LOG", "log"), ("refuse", "refuse"),
                                      (" Refuse ", "refuse"), ("strict", "log"), ("1", "log")])
def test_the_flag_reads_log_or_refuse_and_defaults_to_log(raw, mode):
    assert fal_app.price_guard_mode(raw) == mode


def test_unset_the_flag_is_log(monkeypatch):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    assert fal_app.price_guard_mode() == "log"


# --- log mode: today's behaviour --------------------------------------------------------------------------------


def test_log_mode_runs_a_job_above_the_base_price_and_logs_size_over_base(monkeypatch, caplog):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    meta = _at("kling-o3-t2v", MODELS["kling-o3-t2v"]["price"])
    with caplog.at_level("WARNING", logger="fal-app"):
        assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "15"}) is None
    assert any("size over base" in r.getMessage() for r in caplog.records)
    assert not any("price guard" in r.getMessage() for r in caplog.records)


def test_log_mode_on_an_lcc_base_app_runs_what_main_ran(monkeypatch):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    meta = _at("kling-o3-t2v", 0.001, fleet=False)
    assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "15"}) is None


# --- refuse mode ------------------------------------------------------------------------------------------------


def test_refuse_mode_refuses_a_base_app_job_above_its_price(refuse):
    meta = _at("kling-o3-t2v", MODELS["kling-o3-t2v"]["price"])
    body = fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "15"})
    assert body["code"] == "size_above_price" and body["model_id"] == MODELS["kling-o3-t2v"]["model_id"]
    assert body["quantity"] == 15 and body["cost"] > body["price"] == MODELS["kling-o3-t2v"]["price"]


def test_refuse_mode_runs_a_job_its_price_covers(refuse):
    meta = _at("kling-o3-t2v", 10.0)
    assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "15"}) is None


def test_refuse_mode_holds_on_every_variant_too(refuse):
    catalog = fal_app.with_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    name = sv.variant_name("kling-o3-i2v", "8s")
    body = fal_app.size_check(catalog[name], {"model_id": catalog[name]["model_id"], "prompt": "p", "duration": "10"})
    assert body["code"] == "size_above_price" and body["variant"] == name


def test_refuse_mode_holds_on_an_lcc_host_base_app_and_variant(refuse):
    """A Control Center host (managed_variants, FAL_SIZE_VARIANTS unset) is guarded the same way: callers that reach
    it through Control Center never pass through sdk-service."""
    meta = _at("kling-o3-t2v", MODELS["kling-o3-t2v"]["price"], fleet=False)
    assert not fal_app.size_checked(meta)
    body = fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "15"})
    assert body["code"] == "size_above_price"
    catalog = fal_app.managed_variants({"kling-o3-i2v": MODELS["kling-o3-i2v"]})
    name = sv.variant_name("kling-o3-i2v", "5s")
    body = fal_app.size_check(catalog[name], {"model_id": catalog[name]["model_id"], "prompt": "p", "duration": "8"})
    assert body["code"] == "size_above_price"


def test_refuse_mode_refuses_a_size_it_cannot_read(refuse):
    meta = _at("kling-o3-t2v", 10.0)
    body = fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "long"})
    assert body["code"] == "size_unknown" and body["cost"] is None


def test_refuse_mode_refuses_auto_which_has_no_length(refuse):
    """`duration: "auto"` lets fal pick the length, so its cost is unknown (LPA-819 v5: the schemas no longer offer
    it, and the Agent always sends a length)."""
    meta = _at("seedance-25-t2v", 4.25)
    body = fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "480p",
                                     "duration": "auto"})
    assert body["code"] == "size_unknown"
    # no duration at all: the release's default, 5 s, is injected and priced (no "auto" default)
    assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "480p"}) is None
    assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "480p",
                                     "duration": "5"}) is None


def test_a_host_that_sends_no_default_duration_is_priced_at_fals_own_default(refuse):
    """An LCC base app does not inject defaults: fal renders its own default length ("auto"), not the release's 5 s,
    so the guard prices "auto" (unknown) there; a fleet registration injects 5 s and prices it."""
    lcc = fal_app.managed_variants(MODELS)["seedance-25-t2v"]
    payload = {"model_id": lcc["model_id"], "prompt": "p", "resolution": "480p"}
    assert "duration" not in fal_app.build_input(payload, lcc)
    assert fal_app.price_guard_refusal({**lcc, "price": 4.25}, payload)["code"] == "size_unknown"
    fleet = fal_app.with_variants(MODELS)["seedance-25-t2v"]
    assert fal_app.build_input(payload, fleet)["duration"] == "5"
    assert fal_app.price_guard_refusal({**fleet, "price": 4.25}, payload) is None


def test_refuse_mode_refuses_an_unrated_tier(refuse):
    meta = _at("veo-t2v", 10.0)
    body = fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "resolution": "8k", "duration": "8s"})
    assert body["code"] == "size_unpriced"


def test_an_input_length_job_runs_only_where_the_price_covers_the_longest_input(refuse):
    """An input file whose length was not measured (no probe, or the probe could not read it): a job sized by one
    runs only on an app whose price covers the longest input allowed (the model's top app), and is refused
    `size_unknown` elsewhere."""
    cap = "lipsync"
    payload = {"model_id": MODELS[cap]["model_id"], "video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"}
    body = fal_app.size_check(_at(cap, MODELS[cap]["price"]), payload)
    assert body["code"] == "size_unknown"
    top = max(v["price"] for v in sv.variants_of(cap, MODELS[cap]))
    assert sv.covers(top, sv.bound_cost(MODELS[cap]["size"], sv.fal_arguments(MODELS[cap], payload)))
    assert fal_app.size_check(_at(cap, top), payload) is None


def test_a_model_with_no_provable_cost_keeps_running(refuse, caplog):
    cap = next(c for c, e in MODELS.items() if (e.get("size") or {}).get("exception") and e.get("capacity") != 0)
    meta = _at(cap, MODELS[cap].get("price", 0.0))
    with caplog.at_level("INFO", logger="fal-app"):
        assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p"}) is None
    assert any("price guard" in r.getMessage() and "skipped" in r.getMessage() for r in caplog.records)


def test_a_guard_that_cannot_work_out_the_cost_refuses(refuse, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("sizing bug")

    monkeypatch.setattr(sv, "request_cost", boom)
    meta = _at("kling-o3-t2v", 10.0)
    assert fal_app.size_check(meta, {"model_id": meta["model_id"], "prompt": "p", "duration": "5"})["code"] == "size_unknown"


# --- test A2: Josh's 12/15 examples (LPA-819) ---------------------------------------------------------------------

# (capability, request, fal's published cost, main's price for that app). Each cost is our cost function's; each app
# priced below it refuses the request in refuse mode.
JOSH = [
    ("flux-schnell", {"prompt": "p", "image_size": {"width": 512, "height": 512}}, 0.003, 0.00075),
    ("flux-dev", {"prompt": "p"}, 0.025, 0.00625),
    ("veo-t2v", {"prompt": "p", "duration": "8s", "resolution": "1080p", "generate_audio": True}, 1.20, 0.6),
    ("chatterbox-tts", {"text": "x" * 2000}, 0.05, 0.025),
    ("ltx-q-i2v", {"prompt": "p", "image_url": "https://x/i.png", "num_frames": 121}, 0.2687, 0.053305),
]


@pytest.mark.parametrize("cap,payload,cost,main_price", JOSH, ids=[j[0] for j in JOSH])
def test_a2_josh_examples_an_app_priced_below_the_cost_refuses(refuse, cap, payload, cost, main_price):
    payload = {"model_id": MODELS[cap]["model_id"], **payload}
    for price in (main_price, round(cost - 0.0001, 6)):
        for fleet in (True, False):
            body = fal_app.size_check(_at(cap, price, fleet=fleet), payload)
            assert body is not None and body["code"] == "size_above_price", (cap, price, fleet)
            assert body["cost"] == pytest.approx(cost, abs=5e-5) and body["price"] == price
    assert fal_app.size_check(_at(cap, round(cost + 0.0001, 6)), payload) is None


# --- over HTTP: the refusal comes before fal ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,status,calls", [("refuse", 413, 0), ("log", 202, 1)])
async def test_over_http_refuse_answers_413_before_fal_and_log_runs_it(monkeypatch, mode, status, calls):
    monkeypatch.setenv("FAL_PRICE_GUARD", mode)
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    cap = "kling-o3-t2v"
    client, _ = await _client(fal_app.with_variants({cap: MODELS[cap]}), cap)
    try:
        resp = await client.post("/generate", json={"model_id": MODELS[cap]["model_id"], "prompt": "p",
                                                    "duration": "15"})
        assert resp.status == status
        if status == 413:
            body = await resp.json()
            assert body["code"] == "size_above_price" and body["cost"] > body["price"]
        await asyncio.sleep(0.05)
        assert provider.calls == calls
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_over_http_an_lcc_base_app_refuses_before_fal(monkeypatch):
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    monkeypatch.delenv("FAL_SIZE_VARIANTS", raising=False)
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    cap = "chatterbox-tts"
    catalog = fal_app.managed_variants({cap: {**MODELS[cap], "price": 0.025}})
    client, _ = await _client(catalog, cap)
    try:
        resp = await client.post("/generate", json={"model_id": MODELS[cap]["model_id"], "text": "x" * 2000})
        assert resp.status == 413 and (await resp.json())["code"] == "size_above_price"
        assert provider.calls == 0
    finally:
        await client.close()


# --- LPA-819 S37: the guard measures an input file's length itself ---------------------------------------------------
# Staging 2026-12-16: happywan-edit 480p with a 3.04 s source (6.084 billed seconds, $0.3042) was routed by
# sdk-service to happywan-edit--1080p2s ($0.40), the cheapest covering app; the guard could not measure the source
# and refused it `size_unknown` everywhere but the top app, so the job ended paid_no_work.

import hashlib  # noqa: E402
import struct  # noqa: E402

import media_probe  # noqa: E402

# media_probe.py and net_guard.py are byte-identical copies of livepeer/simple-infra
# agent-fleet/images/sdk-service/{media_probe,net_guard}.py at 142c8eb1: the guard reads a length exactly as
# sdk-service routes by it. Change them there first, then copy them here with the new hashes.
PROBE_COPIES = {
    "media_probe.py": "f6cdfce4aeb29a7e6d8be024812707959b139ecabe02b654c024df0d675962ef",
    "net_guard.py": "89efbe3df310bffae5a9139c9dd27900d642e1984426fd0b422251013a669870",
}
EDIT = "happywan-edit"
SOURCE = "https://storage.googleapis.com/b/source.mp4?sig=x"
SOURCE_S = 73 / 24  # 3.0417 s, the staging source (a 3 s happywan-t2v take)


def _mp4(seconds: float, timescale: int = 24000) -> bytes:
    def box(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(body), kind) + body

    mvhd = b"\0" * 12 + struct.pack(">II", timescale, round(seconds * timescale)) + b"\0" * 80
    return box(b"ftyp", b"isom\0\0\0\0isom") + box(b"moov", box(b"mvhd", mvhd))


@pytest.fixture
def served(monkeypatch):
    """media_probe reads `files` ({url: bytes}) instead of the network; any other URL fails as unreachable."""
    files: dict = {}
    reads: list = []

    def fetch_range(url, start, length, timeout=10.0):
        reads.append(url)
        if url not in files:
            raise OSError("unreachable")
        data = files[url]
        return data[start:start + length], len(data)

    monkeypatch.setattr(media_probe, "fetch_range", fetch_range)
    return files, reads


def _edit(url: str = SOURCE) -> dict:
    return {"model_id": MODELS[EDIT]["model_id"], "prompt": "p", "video_url": url, "resolution": "480p"}


def test_the_probe_files_are_sdk_services_copies():
    for name, digest in PROBE_COPIES.items():
        assert hashlib.sha256((HERE / name).read_bytes()).hexdigest() == digest, name
    dockerfile = (HERE / "Dockerfile").read_text()
    assert "COPY fal-app/media_probe.py fal-app/net_guard.py ./" in dockerfile
    prepare = (HERE.parent / "runtime-app" / "prepare.py").read_text()
    assert '"media_probe.py": repo / "fal-app/media_probe.py"' in prepare
    assert '"net_guard.py": repo / "fal-app/net_guard.py"' in prepare


def test_s37_a_measured_source_runs_on_the_cheapest_covering_app(refuse):
    """The staging job: 3.04 s source + 3.04 s edit = 6.08 billed seconds at 480p, $0.304; the $0.40 app covers it."""
    meta = _at(EDIT, 0.40)
    cost, quantity, reason = sv.request_cost(MODELS[EDIT]["size"], sv.fal_arguments(MODELS[EDIT], _edit()),
                                             {"video_url": SOURCE_S}, limits=False)
    assert reason is None and quantity == pytest.approx(2 * SOURCE_S) and cost == pytest.approx(0.3042, abs=1e-4)
    assert fal_app.size_check(meta, _edit())["code"] == "size_unknown"  # unmeasured: the staging refusal
    assert fal_app.size_check(meta, _edit(), {"video_url": (SOURCE, SOURCE_S)}) is None


def test_a_measured_source_above_the_price_is_refused_size_above_price(refuse):
    body = fal_app.size_check(_at(EDIT, 0.40), _edit(), {"video_url": (SOURCE, 5.0)})  # 10 s billed: $0.50
    assert body["code"] == "size_above_price" and body["cost"] == pytest.approx(0.50)
    assert body["quantity"] == pytest.approx(10.0)


def test_a_length_read_from_another_url_never_sizes_the_job(refuse):
    measured = {"video_url": ("https://storage.googleapis.com/b/short.mp4", 1.0)}
    assert fal_app.size_check(_at(EDIT, 0.40), _edit(), measured)["code"] == "size_unknown"


def test_every_input_must_be_measured(refuse):
    """lipsync bills the longer of video and audio: one measured input is not enough."""
    cap = "lipsync"
    payload = {"model_id": MODELS[cap]["model_id"], "video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"}
    meta = _at(cap, 0.40)  # covers 3 s
    assert fal_app.size_check(meta, payload, {"video_url": ("https://x/v.mp4", 2.0)})["code"] == "size_unknown"
    both = {"video_url": ("https://x/v.mp4", 2.0), "audio_url": ("https://x/a.mp3", 2.9)}
    assert fal_app.size_check(meta, payload, both) is None
    longer = {"video_url": ("https://x/v.mp4", 2.0), "audio_url": ("https://x/a.mp3", 3.5)}
    assert fal_app.size_check(meta, payload, longer)["code"] == "size_above_price"


def test_log_mode_ignores_measured_lengths(monkeypatch):
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    assert fal_app.size_check(_at(EDIT, 0.40), _edit(), {"video_url": (SOURCE, 14.0)}) is None


@pytest.mark.asyncio
async def test_guard_measure_reads_the_header_with_sdk_services_reader(served):
    files, reads = served
    files[SOURCE] = _mp4(SOURCE_S)
    measured = await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=2.0)
    assert measured == {"video_url": (SOURCE, pytest.approx(SOURCE_S))} and reads == [SOURCE]


@pytest.mark.asyncio
async def test_guard_measure_leaves_out_what_it_cannot_read(served):
    files, _ = served
    files[SOURCE] = b"not a media file" * 10
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=2.0) == {}
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit("https://gone.example/v.mp4"), budget_s=2.0) == {}


@pytest.mark.asyncio
async def test_guard_measure_skips_jobs_with_no_input_and_a_zero_budget(served):
    _, reads = served
    meta = _at("kling-o3-t2v", 10.0)
    assert await fal_app.guard_measure(meta, {"model_id": meta["model_id"], "prompt": "p"}) is None
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=0) == {}
    assert reads == []


@pytest.mark.asyncio
async def test_guard_measure_gives_up_at_its_budget(monkeypatch):
    import time

    def slow(url, start, length, timeout=10.0):
        time.sleep(1.0)
        raise OSError("slow")

    monkeypatch.setattr(media_probe, "fetch_range", slow)
    started = time.monotonic()
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=0.2) == {}
    assert time.monotonic() - started < 0.9


def test_the_real_reader_never_fetches_an_internal_address():
    """net_guard refuses the metadata server before any connection: the length is unknown, never read."""
    assert media_probe.measure("http://169.254.169.254/computeMetadata/v1/", "seconds") is None
    assert media_probe.measure("http://localhost:8990/health", "seconds") is None


@pytest.mark.parametrize("raw,budget", [("", 5.0), ("2.5", 2.5), ("0", 0.0), ("-1", 0.0), ("99", 30.0),
                                        ("x", 5.0), ("nan", 5.0)])
def test_the_probe_budget_flag(raw, budget):
    assert fal_app.guard_probe_budget(raw) == budget


@pytest.mark.asyncio
@pytest.mark.parametrize("header,status,calls", [("mp4", 202, 1), ("junk", 413, 0)])
async def test_over_http_the_s37_job_runs_on_the_1080p2s_app_once_measured(monkeypatch, served, header, status,
                                                                            calls):
    files, _ = served
    files[SOURCE] = _mp4(SOURCE_S) if header == "mp4" else b"junk" * 64
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    app_name = sv.variant_name(EDIT, "1080p2s")
    catalog = fal_app.with_variants({EDIT: MODELS[EDIT]})
    assert catalog[app_name]["price"] == pytest.approx(0.40)
    client, _ = await _client(catalog, app_name)
    try:
        resp = await client.post("/generate", json=_edit())
        assert resp.status == status, await resp.text()
        if status == 413:
            assert (await resp.json())["code"] == "size_unknown"
        await asyncio.sleep(0.05)
        assert provider.calls == calls
    finally:
        await client.close()
