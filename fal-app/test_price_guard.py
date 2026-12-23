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


def test_an_unmeasured_input_is_refused_on_every_app_even_the_top_one(refuse):
    """An input file whose length was not measured (no probe, or the probe could not read it) is refused
    `size_unknown` on every app in refuse mode, the top app included (owner: refuse unmeasurable inputs; review
    2026-12-17: the bound at quantity = max sat below the cost of a padded or frame-rate-scaled job at that length).
    Measured, the same job runs where its price covers it."""
    cap = "lipsync"
    payload = {"model_id": MODELS[cap]["model_id"], "video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"}
    for price in (MODELS[cap]["price"], max(v["price"] for v in sv.variants_of(cap, MODELS[cap])), 1000.0):
        assert fal_app.size_check(_at(cap, price), payload)["code"] == "size_unknown", price
    both = {"video_url": ("https://x/v.mp4", 2.0), "audio_url": ("https://x/a.mp3", 2.9)}
    assert fal_app.size_check(_at(cap, 1000.0), payload, both) is None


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
    # resolution auto (fal's default) at 1920x1080, the higher reading: 121 frames are 251 MP at $0.0024075 (fal's
    # page; LPA-819 fal-billing eval). Josh's $0.2687 read 1280x720.
    ("ltx-q-i2v", {"prompt": "p", "image_url": "https://x/i.png", "num_frames": 121}, 0.6042825, 0.053305),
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
import socket  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import media_probe  # noqa: E402

# media_probe.py and net_guard.py are byte-identical copies of livepeer/simple-infra
# agent-fleet/images/sdk-service/{media_probe,net_guard}.py: the guard reads a length exactly as sdk-service routes
# by it. Change them in both repos in step, with the new hashes. media_probe.py: LPA-819 d2 (rule 2), the longest of
# the movie header and every track (proposed for sdk-service as media_probe-change.diff); net_guard.py: 142c8eb1.
PROBE_COPIES = {
    "media_probe.py": "380ff6997bc9a0cc517cdcc9cc1e0bd186840b1ea0d76edb8df69b5e063844c9",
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


def _box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _mp4_tracks(movie_s: float, tracks: list, timescale: int = 1000, version: int = 0) -> bytes:
    """An MP4 whose movie header says `movie_s` and whose tracks are (tkhd seconds, mdhd seconds, mdhd timescale)."""
    def header(seconds, scale):
        if version == 1:
            return b"\1\0\0\0" + b"\0" * 16 + struct.pack(">IQ", scale, round(seconds * scale)) + b"\0" * 80
        return b"\0" * 12 + struct.pack(">II", scale, round(seconds * scale)) + b"\0" * 80

    traks = b""
    for tkhd_s, mdhd_s, media_scale in tracks:
        if version == 1:
            tkhd = b"\1\0\0\0" + b"\0" * 24 + struct.pack(">Q", round(tkhd_s * timescale)) + b"\0" * 60
        else:
            tkhd = b"\0" * 20 + struct.pack(">I", round(tkhd_s * timescale)) + b"\0" * 60
        mdia = _box(b"mdia", _box(b"mdhd", header(mdhd_s, media_scale)) + _box(b"hdlr", b"\0" * 24))
        traks += _box(b"trak", _box(b"tkhd", tkhd) + mdia)
    return _box(b"ftyp", b"isom\0\0\0\0isom") + _box(b"moov", _box(b"mvhd", header(movie_s, timescale)) + traks)


def _read(data: bytes):
    return lambda url, start, length: (data[start:start + length], len(data))


@pytest.mark.parametrize("version", [0, 1])
def test_the_probe_reads_the_longest_track_not_only_the_movie_header(version):
    """LPA-819 d2 (rule 2): fal billed a bria job by frames / fps (73/24 s) while a movie header can say less (an
    edit list, a shorter audio track): the probe answers the longest of the movie header, every tkhd and every mdhd."""
    url = "https://example.com/v.mp4"
    data = _mp4_tracks(3.0, [(3.0, 73 / 24, 24000), (2.9, 2.9, 48000)], version=version)
    assert media_probe.seconds(url, _read(data)) == pytest.approx(73 / 24)
    data = _mp4_tracks(3.0, [(3.2, 3.0, 24000)], version=version)  # a tkhd (edit list) longer than its media
    assert media_probe.seconds(url, _read(data)) == pytest.approx(3.2)
    data = _mp4_tracks(5.0, [(4.0, 4.0, 24000)], version=version)  # the movie header is the longest
    assert media_probe.seconds(url, _read(data)) == pytest.approx(5.0)
    assert media_probe.seconds(url, _read(_mp4(2.5))) == pytest.approx(2.5)  # no tracks: the movie header


def test_the_probe_does_not_size_a_moov_it_cannot_read_whole():
    """A moov larger than one read may hold a longer track out of reach: unknown, never sized short."""
    url = "https://example.com/v.mp4"
    big = _mp4_tracks(3.0, [(3.0, 3.0, 24000)])
    moov_at = big.index(b"moov") - 4
    padded = big[:moov_at] + _box(b"moov", big[moov_at + 8:] + _box(b"free", b"\0" * media_probe.HEAD_BYTES))
    assert media_probe.seconds(url, _read(padded)) is None
    assert media_probe.seconds(url, _read(big)) == pytest.approx(3.0)


@pytest.fixture
def served(monkeypatch):
    """The guard's fetch (probe_fetch_range, which media_probe reads through) serves `files` ({url: bytes}) instead
    of the network; any other URL fails as unreachable."""
    files: dict = {}
    reads: list = []

    def fetch_range(url, start, length, deadline):
        reads.append(url)
        if url not in files:
            raise OSError("unreachable")
        data = files[url]
        return data[start:start + length], len(data)

    monkeypatch.setattr(fal_app, "probe_fetch_range", fetch_range)
    return files, reads


def _edit(url: str = SOURCE) -> dict:
    return {"model_id": MODELS[EDIT]["model_id"], "prompt": "p", "video_url": url, "resolution": "480p"}


def test_the_probe_files_are_sdk_services_copies():
    for name, digest in PROBE_COPIES.items():
        assert hashlib.sha256((HERE / name).read_bytes()).hexdigest() == digest, name
    dockerfile = (HERE / "Dockerfile").read_text()
    assert "COPY fal-app/media_probe.py fal-app/net_guard.py ./" in dockerfile
    allowed = (HERE.parent / ".dockerignore").read_text().splitlines()  # the build context is an allowlist
    assert "!fal-app/media_probe.py" in allowed and "!fal-app/net_guard.py" in allowed
    assert '"Pillow>=10"' in dockerfile and "'Pillow>=10'" in (HERE.parent / "runtime-app" / "Dockerfile").read_text()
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
    """lipsync bills its output, which sync_mode cut_off (the default) ends at the shorter input, plus 0.1 s (LPA-819
    fal-billing eval); other modes run to the longer. Either way one measured input is not enough."""
    cap = "lipsync"
    payload = {"model_id": MODELS[cap]["model_id"], "video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"}
    meta = _at(cap, 0.40)  # covers 3 s
    assert fal_app.size_check(meta, payload, {"video_url": ("https://x/v.mp4", 2.0)})["code"] == "size_unknown"
    both = {"video_url": ("https://x/v.mp4", 2.0), "audio_url": ("https://x/a.mp3", 2.9)}
    assert fal_app.size_check(meta, payload, both) is None
    longer = {"video_url": ("https://x/v.mp4", 2.0), "audio_url": ("https://x/a.mp3", 3.5)}
    assert fal_app.size_check(meta, payload, longer) is None  # cut_off: 2.1 s
    assert fal_app.size_check(meta, {**payload, "sync_mode": "loop"}, longer)["code"] == "size_above_price"
    both_long = {"video_url": ("https://x/v.mp4", 3.5), "audio_url": ("https://x/a.mp3", 4.0)}
    assert fal_app.size_check(meta, payload, both_long)["code"] == "size_above_price"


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

    def slow(url, start, length, deadline):
        time.sleep(1.0)
        raise OSError("slow")

    monkeypatch.setattr(fal_app, "probe_fetch_range", slow)
    started = time.monotonic()
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=0.2) == {}
    assert time.monotonic() - started < 0.9


def test_the_real_reader_never_fetches_an_internal_address():
    """net_guard refuses the metadata server before any connection: the length is unknown, never read."""
    assert media_probe.measure("http://169.254.169.254/computeMetadata/v1/", "seconds") is None
    assert media_probe.measure("http://localhost:8990/health", "seconds") is None
    assert fal_app.measure_inputs({"video_url": "http://169.254.169.254/computeMetadata/v1/"}, ["video_url"],
                                  "seconds", time.monotonic() + 2.0) == {}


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


# --- a hard deadline on the probe thread, and no queue (LPA-819 S37 review) ------------------------------------


@pytest.mark.parametrize("cdn_address", ["1.1.1.1", "192.168.1.1"])
def test_probe_connects_only_to_checked_public_addresses_on_every_hop(monkeypatch, cdn_address):
    from io import BytesIO
    from unittest.mock import Mock

    addresses = {"media.example": "8.8.8.8", "cdn.example": cdn_address}
    lookups = []

    def resolve(host, port, *_):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (addresses[host], port))]

    redirect, final = Mock(), Mock()
    redirect.makefile.return_value = BytesIO(
        b"HTTP/1.1 302 Found\r\nLocation: http://cdn.example/v.mp4\r\nContent-Length: 0\r\n\r\n")
    final.makefile.return_value = BytesIO(b"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-0/12\r\n"
                                        b"Content-Length: 1\r\n\r\nx")
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    new_socket = Mock(side_effect=[redirect, final])
    monkeypatch.setattr(socket, "socket", new_socket)
    monkeypatch.setenv("http_proxy", "http://proxy.example:8080")
    monkeypatch.setenv("no_proxy", "")
    with fal_app.ProbeDeadline(time.monotonic() + 2.0) as deadline:
        url = "http://media.example/v.mp4"
        if cdn_address == "1.1.1.1":
            assert fal_app.probe_fetch_range(url, 0, 1, deadline) == (b"x", 12)
            final.connect.assert_called_once_with((cdn_address, 80))
        else:
            with pytest.raises(fal_app.net_guard.BlockedAddress):
                fal_app.probe_fetch_range(url, 0, 1, deadline)
            assert new_socket.call_count == 1
            final.connect.assert_not_called()
    assert lookups == ["media.example", "cdn.example"]
    redirect.connect.assert_called_once_with(("8.8.8.8", 80))


@pytest.fixture
def drip_server(monkeypatch):
    """A local server that drips its response headers one byte every 0.2 s (so each recv returns well inside the
    socket timeout), let through net_guard for the test. Yields its URL."""
    import net_guard

    monkeypatch.setattr(net_guard, "_is_public", lambda address: address == "127.0.0.1")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    stop = threading.Event()

    def drip(conn):
        try:
            conn.recv(4096)
            for ch in b"HTTP/1.1 206 OK\r\nX-Pad: " + b"a" * 200:
                if stop.is_set():
                    break
                conn.send(bytes([ch]))
                time.sleep(0.2)
        except OSError:
            pass
        finally:
            conn.close()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=drip, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}/v.mp4"
    stop.set()
    srv.close()


@pytest.fixture
def tls_drip_server(monkeypatch, tmp_path):
    """drip_server over TLS: a self-signed certificate the probe is told to trust (fal_app._PROBE_SSL_CONTEXT); the
    handshake completes at once, then the response headers drip one byte every 0.2 s. Yields its https URL."""
    import ssl
    import subprocess

    import net_guard

    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(cert, key)
    monkeypatch.setattr(fal_app, "_PROBE_SSL_CONTEXT", ssl.create_default_context(cafile=str(cert)))
    monkeypatch.setattr(net_guard, "_is_public", lambda address: address == "127.0.0.1")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    stop = threading.Event()

    def drip(conn):
        try:
            tls = server_ctx.wrap_socket(conn, server_side=True)
            tls.recv(4096)
            for ch in b"HTTP/1.1 206 OK\r\nX-Pad: " + b"a" * 200:
                if stop.is_set():
                    break
                tls.send(bytes([ch]))
                time.sleep(0.2)
        except OSError:
            pass
        finally:
            conn.close()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=drip, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield f"https://127.0.0.1:{srv.getsockname()[1]}/v.mp4"
    stop.set()
    srv.close()


def test_a_dripping_https_server_frees_the_probe_thread_at_the_deadline(tls_drip_server):
    """The deadline also ends an https probe: the TLS wrap detaches the socket the probe tracked, so the deadline
    keeps a duplicate of it (ProbeDeadline.track) and shuts that (review of 151e7f9)."""
    started = time.monotonic()
    assert fal_app.measure_inputs({"video_url": tls_drip_server}, ["video_url"], "seconds", started + 0.6) == {}
    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_a_probe_cancelled_before_it_runs_gives_its_slot_back(monkeypatch):
    """A work item cancelled while still queued never runs _measure_in_slot; its slot comes back anyway."""
    import concurrent.futures

    class Queued(concurrent.futures.Future):
        pass

    class Pool:
        def submit(self, *a, **k):
            work = Queued()
            work.cancel()  # still queued: cancel() succeeds and the done callbacks run
            return work

    free_before = fal_app._GUARD_PROBE_SLOTS._value
    monkeypatch.setattr(fal_app, "_guard_probe_pool", lambda: Pool())
    try:
        await fal_app.guard_measure(_at(EDIT, 0.40), _edit("https://example.com/v.mp4"), budget_s=0.5)
    except BaseException:  # noqa: BLE001 - a cancelled future may surface as CancelledError; the slot is what matters
        pass
    assert fal_app._GUARD_PROBE_SLOTS._value == free_before


def test_a_dripping_server_frees_the_probe_thread_at_the_deadline(drip_server):
    """urllib's timeout bounds each recv, not the request: the deadline shuts the socket, so the thread is back at
    once (the dripped headers alone would take 40 s)."""
    started = time.monotonic()
    assert fal_app.measure_inputs({"video_url": drip_server}, ["video_url"], "seconds", started + 0.6) == {}
    assert time.monotonic() - started < 1.2


@pytest.mark.asyncio
async def test_after_a_dripping_server_every_probe_slot_is_free_again(drip_server):
    started = time.monotonic()
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(drip_server), budget_s=0.6) == {}
    # The wait gives up at the budget (plus its grace); the worker thread itself has stopped by then or just after.
    for _ in range(50):
        if fal_app._GUARD_PROBE_SLOTS._value == fal_app.GUARD_PROBE_THREADS:
            break
        await asyncio.sleep(0.02)
    assert fal_app._GUARD_PROBE_SLOTS._value == fal_app.GUARD_PROBE_THREADS
    assert time.monotonic() - started < 1.8


def test_a_slow_dns_answer_never_holds_the_probe_thread(monkeypatch):
    real = socket.getaddrinfo
    asked = []

    def slow(host, *args, **kwargs):
        if host == "slow-dns.example":
            asked.append(host)
            time.sleep(3.0)
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    started = time.monotonic()
    url = "https://slow-dns.example/v.mp4"
    assert fal_app.measure_inputs({"video_url": url}, ["video_url"], "seconds", started + 0.5) == {}
    assert time.monotonic() - started < 1.0 and asked == ["slow-dns.example"]


@pytest.mark.asyncio
async def test_a_busy_pool_answers_unknown_at_once_and_never_queues(served, monkeypatch):
    files, reads = served
    files[SOURCE] = _mp4(SOURCE_S)
    busy = threading.BoundedSemaphore(fal_app.GUARD_PROBE_THREADS)
    for _ in range(fal_app.GUARD_PROBE_THREADS):
        busy.acquire()
    monkeypatch.setattr(fal_app, "_GUARD_PROBE_SLOTS", busy)
    started = time.monotonic()
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=5.0) == {}
    assert time.monotonic() - started < 0.1 and reads == []
    busy.release()  # one thread frees up: the next job is measured, and gives its slot back
    assert await fal_app.guard_measure(_at(EDIT, 0.40), _edit(), budget_s=5.0) == {
        "video_url": (SOURCE, pytest.approx(SOURCE_S))}
    assert busy._value == 1


# --- megapixels (Pillow) -----------------------------------------------------------------------------------------

FILL = "flux-fill"
IMAGE = "https://storage.googleapis.com/b/source.png?sig=x"


def _png(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(out, format="PNG")
    return out.getvalue()


@pytest.mark.asyncio
async def test_a_measured_image_is_admitted_on_flux_fill_1mp(refuse, served):
    """media_probe reads megapixels with Pillow (in the image since S37's review): a 0.75 MP image runs on the 1 MP
    app; unmeasured it would be bounded at 4 MP and refused there."""
    files, reads = served
    files[IMAGE] = _png(1024, 768)
    catalog = fal_app.with_variants({FILL: MODELS[FILL]})
    meta = catalog[sv.variant_name(FILL, "1mp")]
    payload = {"model_id": MODELS[FILL]["model_id"], "prompt": "p", "image_url": IMAGE,
               "mask_url": "https://storage.googleapis.com/b/mask.png"}
    measured = await fal_app.guard_measure(meta, payload, budget_s=2.0)
    assert measured == {"image_url": (IMAGE, pytest.approx(0.75))} and reads == [IMAGE]
    assert fal_app.size_check(meta, payload, measured) is None
    assert fal_app.size_check(meta, payload)["code"] == "size_unknown"
    files[IMAGE] = _png(2048, 1024)  # 2 MP: above the 1 MP app's price
    assert fal_app.size_check(meta, payload, await fal_app.guard_measure(meta, payload, budget_s=2.0))["code"] == (
        "size_above_price")


# --- a retried submit reuses the admitted measurement ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_retried_submit_reuses_the_lengths_it_was_admitted_with(monkeypatch, served):
    """Sessions.submit validates before its same-payload check: a retry of the admitted payload must not probe
    again (a second probe could miss its budget and answer 413 while the first job runs)."""
    files, reads = served
    files[SOURCE] = _mp4(SOURCE_S)
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    monkeypatch.setenv("FAL_SIZE_VARIANTS", "1")
    provider = Provider()
    monkeypatch.setattr(fal_app.fal_client, "submit_async", provider.submit, raising=False)
    client, _ = await _client(fal_app.with_variants({EDIT: MODELS[EDIT]}), sv.variant_name(EDIT, "1080p2s"))
    try:
        assert (await client.post("/generate", json=_edit())).status == 202
        files[SOURCE] = b"junk" * 64  # a second probe would now read nothing and refuse size_unknown
        resp = await client.post("/generate", json=_edit())
        assert resp.status == 202, await resp.text()
        assert reads == [SOURCE]
        other = await client.post("/generate", json={**_edit(), "prompt": "q"})  # a different payload: conflict
        assert other.status in (409, 413)
        await asyncio.sleep(0.05)
        assert provider.calls == 1
    finally:
        await client.close()


# --- LCC hosts: variants sized by an input file's length (PR 54) -------------------------------------------------


def _lcc_input_variants(cap: str, *, paused: bool = False) -> dict:
    base = {**MODELS[cap], "managed_base_paused": True} if paused else MODELS[cap]
    return {n: m for n, m in fal_app.managed_variants({cap: base}).items() if m.get("variant_of") == cap}


@pytest.mark.parametrize("cap", ["happywan-edit", "happywan-extend", "lipsync", "sync-lipsync-v3", "sonilo-v2m"])
def test_an_lcc_host_registers_input_length_variants_only_with_refuse(monkeypatch, cap):
    """Without refuse an LCC host cannot measure the input, so these variants are not registered (main's check would
    refuse every job). With refuse the host reads each input's length, so every variant runs."""
    monkeypatch.delenv("FAL_PRICE_GUARD", raising=False)
    assert _lcc_input_variants(cap) == {}
    monkeypatch.setenv("FAL_PRICE_GUARD", "refuse")
    assert len(_lcc_input_variants(cap)) == len(MODELS[cap]["size"]["variants"])


@pytest.mark.parametrize("paused", [False, True])
def test_an_lcc_input_length_variant_is_priced_at_the_measured_length(refuse, paused):
    """An LCC variant runs a job its price covers at the length this host read, and refuses a longer input, an input
    it could not read, and a length read from another URL. Main's check, which cannot measure, is not run."""
    variants = _lcc_input_variants(EDIT, paused=paused)
    meta = {**next(iter(variants.values())), "price": 0.40}
    assert meta["managed_variant"]
    assert fal_app.size_check(meta, _edit(), {"video_url": (SOURCE, SOURCE_S)}) is None  # 6.08 s billed: $0.304
    assert fal_app.size_check(meta, _edit(), {"video_url": (SOURCE, 5.0)})["code"] == "size_above_price"
    assert fal_app.size_check(meta, _edit())["code"] == "size_unknown"
    other = {"video_url": ("https://storage.googleapis.com/b/short.mp4", 1.0)}
    assert fal_app.size_check(meta, _edit(), other)["code"] == "size_unknown"


def test_the_control_center_definition_lists_what_a_refuse_host_registers(refuse):
    """generate.py lists every variant an LCC host registers with refuse (the definition sets it), so the runtime's
    catalog matches its apps."""
    import sys
    sys.path.insert(0, str(HERE.parent / "runtime-app"))
    import generate
    catalog = {"models": {cap: MODELS[cap] for cap in ("happywan-edit", "lipsync", "kling-o3-i2v")},
               "shared": {}}
    listed = {name for name, _ in generate.fal_apps(catalog)}
    registered = {fal_app.app_id_for(n, m) for n, m in fal_app.managed_variants(catalog["models"]).items()}
    assert listed == registered
