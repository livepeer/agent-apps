"""Exercise frame anchors, moving mattes and protected motion with real media."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from livepeer_tool_ffmpeg import tool_app
from livepeer_tool_ffmpeg import regional
from livepeer_tool_ffmpeg.regional import _Layer, _Sampler, _render_layers, _schedule, sdk
from livepeer_tool_ffmpeg.supervise import run
from livepeer_tool_sdk import ToolError

WIDTH, HEIGHT, FPS = 128, 96, 24


def _ffmpeg(*args, **kwargs):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-filter_threads", "1", *args], check=True, **kwargs,
    )


def _write_video(path, frames, *, audio=False):
    # Lossless RGB keeps the assertions about protected regions independent of
    # the input encoder. The artefact still goes through the production encoder.
    fmt = "gray" if frames.ndim == 3 else {3: "rgb24", 4: "rgba"}[frames.shape[-1]]
    args = [
        "-f", "rawvideo", "-pixel_format", fmt, "-video_size", f"{WIDTH}x{HEIGHT}",
        "-framerate", str(FPS), "-i", "pipe:0",
    ]
    if audio:
        args += [
            "-f", "lavfi", "-i", "aevalsrc='if(between(t,0.96,1.04),0.4*sin(2*PI*700*t),0)':s=48000",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
            "-shortest", "-c:a", "pcm_s16le",
        ]
    args += ["-c:v", "ffv1", "-threads", "1", str(path)]
    _ffmpeg(*args, input=frames.tobytes())


def _read_video(path):
    raw = _ffmpeg(
        "-i", str(path), "-map", "0:v:0", "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        capture_output=True,
    ).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, HEIGHT, WIDTH, 3)


def _streams(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path),
    ]))["streams"]


def _audio_onset(path):
    audio = _ffmpeg("-i", str(path), "-map", "0:a:0", "-f", "f32le", "pipe:1", capture_output=True).stdout
    return np.flatnonzero(np.abs(np.frombuffer(audio, dtype="<f4")) > 0.1)[0] / 48000


def _call(monkeypatch, tmp_path, name, params, assets):
    urls = {f"https://example.test/{key}": value for key, value in assets.items()}
    monkeypatch.setattr(sdk, "fetch_inputs", lambda keys, *a, **kw: [urls[k] for k in keys])
    result = tool_app.handle(name, {"params": params, "work_dir": tmp_path / name})
    return result, result["_output_abs_path"]


def _anchors(*points):
    return [{"output_frame": out, "source_frame": src} for out, src in points]


def test_schedule_exact_anchors_easing_and_hold():
    start, linear = _schedule(_anchors((62, 53), (89, 74), (131, 142), (158, 165)), "linear")
    assert start == 62
    assert [linear[frame - start] for frame in (62, 89, 131, 158)] == [53, 74, 142, 165]
    _, eased = _schedule(_anchors((0, 0), (8, 8), (10, 8), (18, 14)), "ease_in_out")
    assert eased[1] < 1
    assert eased[8:11] == [8, 8, 8]
    assert eased == sorted(eased)
    assert eased[-1] == 14


@pytest.mark.parametrize("points", [((1, 0), (1, 1)), ((0, 3), (1, 2))])
def test_schedule_rejects_invalid_order(points):
    with pytest.raises(ToolError, match="time_map"):
        _schedule(_anchors(*points), "linear")


def test_optical_flow_moves_a_texture_and_its_matte_together():
    rng = np.random.default_rng(21)
    texture = rng.integers(125, 255, (40, 32, 1), dtype=np.uint8)
    pixels = np.zeros((2, HEIGHT, WIDTH, 3), np.uint8)
    masks = np.zeros((2, HEIGHT, WIDTH), np.uint8)
    for index, x in enumerate((32, 44)):
        pixels[index, 28:68, x:x + 32] = texture
        masks[index, 28:68, x:x + 32] = 255
    frame, mask = _Sampler(pixels, masks, "optical_flow").at(0.5)
    assert mask[48, 40:66].min() >= 220
    assert mask[48, 34] < 100
    assert mask[48, 73] < 100
    assert frame[45:52, 41:66].mean() > 150


def test_feathering_and_protection_apply_over_overlapping_layers():
    base = np.full((2, HEIGHT, WIDTH, 3), 30, np.uint8)
    mask = np.zeros((2, HEIGHT, WIDTH), np.uint8)
    mask[:, 24:64, 24:96] = 255
    protection = np.zeros_like(mask)
    protection[0, 36:48, 36:48] = 255
    protection[1, 36:48, 78:90] = 255
    protection[:, 36:48, 60:72] = 128
    layers = [
        _Layer(0, range(2), _Sampler(np.full_like(base, value), mask, "nearest"), 6)
        for value in (190, 230)
    ]
    frame, next_frame = _render_layers(base, layers, protection)
    assert np.all(frame[40, 40] == 30)
    assert np.all(frame[40, 65] == 130)
    assert np.all(frame[40, 80] == 230)
    assert np.all(frame[40, 12] == 30)
    assert np.all((30 < frame[40, 24]) & (frame[40, 24] < 230))
    assert np.all(next_frame[40, 40] == 230)
    assert np.all(next_frame[40, 80] == 30)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    tmp_path = tmp_path_factory.mktemp("regional-media")
    base = np.full((191, HEIGHT, WIDTH, 3), 24, np.uint8)
    protection = np.zeros((191, HEIGHT, WIDTH), np.uint8)
    for index in range(191):
        x = 34 + index % 24
        base[index, 30:46, x:x + 16] = [30, 110, 240]
        protection[index, 30:46, x:x + 16] = 255
    replacement = np.full((166, HEIGHT, WIDTH, 3), 24, np.uint8)
    head_mask = np.zeros((166, HEIGHT, WIDTH, 4), np.uint8)
    for index in range(166):
        x = 8 + index // 3
        replacement[index, 22:54, x:x + 20] = [20, 230, 40]
        head_mask[index, 22:54, x:x + 20, 3] = 255
        replacement[index, 64:84, 8 + index // 2:28 + index // 2] = [240, 30, 20]

    assets = {key: tmp_path / f"{key}.mkv" for key in ("base", "source", "head", "protect")}
    _write_video(assets["base"], base, audio=True)
    _write_video(assets["source"], replacement)
    _write_video(assets["head"], head_mask)
    _write_video(assets["protect"], protection)
    assets["hand"] = tmp_path / "hand.png"
    mask = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
    mask[60:90, :, 3] = 255
    Image.fromarray(mask).save(assets["hand"])
    return assets, base


def test_composite_retains_base_timeline_with_independent_layer_maps(monkeypatch, tmp_path, media):
    assets, base = media
    head = _anchors((62, 53), (89, 74), (131, 142), (158, 165))
    result, path = _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
        "base_url": "https://example.test/base", "fps": 24, "total_frames": 191,
        "protection_mask_url": "https://example.test/protect",
        "layers": [
            {"source_url": "https://example.test/source", "mask_url": "https://example.test/head",
             "mask_channel": "alpha", "feather_px": 3, "time_map": head, "easing": "ease_in_out"},
            {"source_url": "https://example.test/source", "mask_url": "https://example.test/hand",
             "mask_channel": "alpha", "time_map": _anchors((30, 4), (120, 4))},
        ],
    }, assets)
    actual = _read_video(path)
    assert len(actual) == result["metadata"]["total_frames"] == 191
    assert sorted(p.name for p in (tmp_path / "ffmpeg-masked-composite").iterdir()) == ["out.mp4"]
    for frame, source in ((62, 53), (89, 74), (131, 142), (158, 165)):
        x = 8 + source // 3
        assert actual[frame, 24:27, x + 5:x + 15, 1].mean() > 145
    # Near the moving left edge, linear timing would expose the green pixel sooner.
    assert actual[150, 24:29, 61, 1].mean() < 70
    # Near the right edge, a nearest-frame sample exposes more green than flow.
    assert 35 < actual[135, 24:29, 76, 1].mean() < 115
    assert actual[60, 70:80, 15:24, 0].mean() > 210
    assert actual[121, 70:80, 15:24, 0].mean() < 50
    for index in range(len(base)):
        x = 34 + index % 24
        wanted = base[index, 33:43, x + 4:x + 12].astype(int)
        delivered = actual[index, 33:43, x + 4:x + 12].astype(int)
        assert np.abs(wanted - delivered).mean() < 10
    assert actual[61, 24:27, 20:40, 1].mean() < 50
    assert actual[159, 24:27, 60:80, 1].mean() < 50
    video, audio = _streams(path)
    assert video["avg_frame_rate"] == "24/1"
    assert abs(float(video["duration"]) - 191 / 24) < 0.001
    assert abs(float(audio["duration"]) - 191 / 24) < 0.03
    assert abs(_audio_onset(path) - _audio_onset(assets["base"])) < 0.003


def test_retime_with_exact_output_duration_and_no_audio(monkeypatch, tmp_path, media):
    assets, _ = media
    result, path = _call(monkeypatch, tmp_path, "ffmpeg-retime", {
        "source_url": "https://example.test/base", "fps": 12, "total_frames": 9,
        "time_map": _anchors((0, 5), (4, 5), (8, 9)), "easing": "ease_in_out",
    }, assets)
    actual = _read_video(path)
    assert len(actual) == result["metadata"]["total_frames"] == 9
    assert np.abs(actual[0].astype(int) - actual[4]).mean() < 2
    assert np.abs(actual[0, 30:46, 40:62].astype(int) - actual[8, 30:46, 40:62]).mean() > 25
    streams = _streams(path)
    assert [stream["codec_type"] for stream in streams] == ["video"]
    assert streams[0]["avg_frame_rate"] == "12/1"
    assert float(streams[0]["duration"]) == 0.75


def test_contract_rejects_nested_missing_fields_and_out_of_range_map(tmp_path):
    with pytest.raises(ToolError, match=r"layers\[0\]\.mask_url"):
        tool_app.handle("ffmpeg-masked-composite", {
            "params": {"base_url": "https://example.test/base", "layers": [
                {"source_url": "https://example.test/source"},
            ]},
            "work_dir": tmp_path,
        })


def test_composite_rejects_map_outside_explicit_output_before_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(sdk, "fetch_inputs", lambda *a, **kw: pytest.fail("invalid request downloaded media"))
    with pytest.raises(ToolError, match="exceeds the output"):
        tool_app.handle("ffmpeg-masked-composite", {
            "work_dir": tmp_path,
            "params": {"base_url": "https://example.test/base", "total_frames": 10, "layers": [
                {"source_url": "https://example.test/source", "mask_url": "https://example.test/mask",
                 "time_map": _anchors((0, 0), (10, 10))},
            ]},
        })


@pytest.mark.parametrize("coarse_time_base", [False, True])
def test_composite_rejects_a_moving_matte_with_a_dropped_frame(monkeypatch, tmp_path, media, coarse_time_base):
    assets, _ = media
    dropped = tmp_path / ("dropped.mp4" if coarse_time_base else "dropped.mkv")
    codec = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-video_track_timescale", "24"] if coarse_time_base else ["-c:v", "ffv1"]
    _ffmpeg("-i", str(assets["head"]), "-vf", "select='not(eq(n,4))'", "-fps_mode", "passthrough",
            *codec, str(dropped))
    with pytest.raises(ToolError, match="presentation times"):
        _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
            "base_url": "https://example.test/base", "total_frames": 20,
            "layers": [{"source_url": "https://example.test/source", "mask_url": "https://example.test/dropped"}],
        }, {**assets, "dropped": dropped})


def test_untimed_layer_rejects_irregular_presentation_times(monkeypatch, tmp_path, media):
    assets, _ = media
    irregular = tmp_path / "irregular.mp4"
    _ffmpeg("-i", str(assets["source"]), "-vf", "settb=1/24000,setpts='N*1000+if(eq(N,4),750,0)'",
            "-fps_mode", "passthrough", "-c:v", "libx264", "-bf", "0", "-enc_time_base", "1:24000",
            "-video_track_timescale", "24000", str(irregular))
    probe = regional._probe_stream

    def matching_average(path, **kwargs):
        profile = probe(path, **kwargs)
        if path == irregular:
            profile["avg_fps"] = "24/1"
        return profile

    monkeypatch.setattr(regional, "_probe_stream", matching_average)
    with pytest.raises(ToolError, match="layer without time_map must match the base frame cadence"):
        _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
            "base_url": "https://example.test/base", "total_frames": 20,
            "layers": [{"source_url": "https://example.test/irregular", "mask_url": "https://example.test/hand",
                        "mask_channel": "alpha"}],
        }, {**assets, "irregular": irregular})


def test_video_probe_skips_attached_cover(monkeypatch, tmp_path):
    streams = [
        {"codec_type": "video", "index": 0, "width": 64, "height": 64, "disposition": {"attached_pic": 1}},
        {"codec_type": "video", "index": 1, "width": WIDTH, "height": HEIGHT, "r_frame_rate": "24/1"},
    ]
    result = SimpleNamespace(stdout=json.dumps({"streams": streams}))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: result)
    media = regional._Media.open(tmp_path / "cover-and-video")
    assert (media.size, media.profile["video_index"], media.rate) == ((WIDTH, HEIGHT), 1, FPS)


def test_untagged_hd_preserves_color_and_uses_verified_nominal_cadence(monkeypatch, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    base = tmp_path / "untagged.mp4"
    matte = tmp_path / "luma.mp4"
    for path, filtergraph in (
        (base, "color=0x00af40:size=1280x720:rate=24"),
        (matte, "color=black:size=1280x720:rate=24,drawbox=x=640:y=0:w=640:h=720:color=white:t=fill"),
    ):
        _ffmpeg("-f", "lavfi", "-i", filtergraph, "-frames:v", "72", "-c:v", "libx264", "-threads", "1",
                "-pix_fmt", "yuv420p", "-video_track_timescale", "24000", str(path))

    probe = regional._probe_stream

    def rounded_average(path, **kwargs):
        profile = probe(path, **kwargs)
        if path == base:
            assert profile["color_space"] in (None, "unknown", "unspecified")
            profile["avg_fps"] = "737280/30719"
        return profile

    monkeypatch.setattr(regional, "_probe_stream", rounded_average)
    with ExitStack() as stack:
        coverage = regional._decode(stack, regional._Media.open(matte, matte=True), 1, "luma")[0]
    assert (coverage[360, 100], coverage[360, 800]) == (0, 255)
    result, rendered = _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
        "base_url": "https://example.test/base", "layers": [
            {"source_url": "https://example.test/base", "mask_url": "https://example.test/luma"},
        ],
    }, {"base": base, "luma": matte})

    def first_yuv(path):
        raw = _ffmpeg("-i", str(path), "-frames:v", "1", "-threads", "1", "-f", "rawvideo",
                      "-pix_fmt", "yuv420p", "pipe:1", capture_output=True).stdout
        return np.frombuffer(raw, np.uint8).astype(np.int16)

    assert result["metadata"]["fps"] == FPS
    assert np.abs(first_yuv(base) - first_yuv(rendered)).mean() < 3


@pytest.mark.parametrize("transparency", [None, 0])
def test_indexed_alpha_requires_transparency_metadata(monkeypatch, tmp_path, media, transparency):
    assets, _ = media
    matte = tmp_path / "indexed.png"
    Image.new("P", (WIDTH, HEIGHT)).save(matte, transparency=transparency)
    params = {
        "base_url": "https://example.test/base", "total_frames": 20,
        "layers": [{"source_url": "https://example.test/source", "mask_url": "https://example.test/indexed",
                    "mask_channel": "alpha"}],
    }
    if transparency is None:
        with pytest.raises(ToolError, match="matte does not carry alpha"):
            _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", params, {**assets, "indexed": matte})
    else:
        result, _ = _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", params, {**assets, "indexed": matte})
        assert result["metadata"]["total_frames"] == 20


def test_whole_clip_and_opaque_layer_use_the_same_fractional_schedule(monkeypatch, tmp_path, media):
    assets, _ = media
    matte = tmp_path / "opaque.png"
    Image.new("L", (WIDTH, HEIGHT), 255).save(matte)
    timing = {"time_map": _anchors((0, 24), (8, 30), (23, 36)), "easing": "ease_in_out"}
    source = {"source_url": "https://example.test/source", **timing}
    _, retimed = _call(monkeypatch, tmp_path, "ffmpeg-retime", source, assets)
    _, composite = _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
        "base_url": "https://example.test/base", "total_frames": 24,
        "layers": [{**source, "mask_url": "https://example.test/opaque"}],
    }, {**assets, "opaque": matte})
    assert np.array_equal(_read_video(retimed), _read_video(composite))


def test_no_raw_spool_or_full_length_reservation(monkeypatch, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    base = tmp_path / "base.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=gray:size=854x480:rate=24", "-frames:v", "12", "-c:v", "libx264", str(base))
    matte = tmp_path / "matte.png"
    Image.new("L", (854, 480), 255).save(matte)
    monkeypatch.setenv("LIVEPEER_TOOL_SCRATCH_SLOTS", "2")

    def check_space(path, size):
        assert size == 256 * 1024**2
        assert not list(path.rglob("*.raw"))

    monkeypatch.setattr(sdk, "require_free_space", check_space)
    result, _ = _call(monkeypatch, tmp_path, "ffmpeg-masked-composite", {
        "base_url": "https://example.test/base", "layers": [
            {"source_url": "https://example.test/base", "mask_url": "https://example.test/matte"},
        ],
    }, {"base": base, "matte": matte})
    assert result["metadata"]["total_frames"] == 12


def test_retime_honors_managed_artifact_limit(monkeypatch, tmp_path, media):
    assets, _ = media
    monkeypatch.setenv("LIVEPEER_TOOL_MAX_ARTIFACT_BYTES", "1000")
    with pytest.raises(ToolError, match="output limit") as exc:
        _call(monkeypatch, tmp_path, "ffmpeg-retime", {
            "source_url": "https://example.test/base", "time_map": _anchors((0, 0), (24, 24)),
        }, assets)
    assert exc.value.status == 413


def test_retime_map_must_start_at_zero(tmp_path):
    with pytest.raises(ToolError, match="span output frames"):
        tool_app.handle("ffmpeg-retime", {
            "params": {"source_url": "https://example.test/source", "time_map": _anchors((2, 0), (4, 2))},
            "work_dir": tmp_path,
        })


def test_pipe_timeout_when_no_decoder_frame_arrives(monkeypatch):
    monkeypatch.setattr(regional, "PIPE_TIMEOUT_S", 0.02)
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stream, os.fdopen(writer, "wb"):
        with pytest.raises(ToolError, match="timed out transferring"):
            regional._transfer(stream, bytearray(4))


def test_decoder_failure_after_last_frame_is_reported():
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as stream:
        stream.write(bytes(4))
    with os.fdopen(reader, "rb") as stream:
        frames = regional._Frames(SimpleNamespace(stdout=stream, wait=lambda timeout: 1), 1, (2, 2))
        with pytest.raises(ToolError, match="could not finish decoding"):
            frames[0]


@pytest.mark.skipif(os.environ.get("VERIFY_MANAGED_REGIONAL_LOAD") != "1", reason="managed image resource check")
def test_two_managed_workers_complete_at_the_supported_render_limit(tmp_path):
    source = tmp_path / "testsrc.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24", "-frames:v", "360", "-c:v", "libx264",
            "-preset", "ultrafast", "-threads", "2", str(source))
    params = {
        "base_url": "https://example.test/video", "protection_mask_url": "https://example.test/video",
        "layers": [
            {"source_url": "https://example.test/video", "mask_url": "https://example.test/video",
             "feather_px": 64, "time_map": _anchors((0, 0), (359, 306 + offset)), "easing": "ease_in_out"}
            for offset in range(4)
        ],
    }
    # Run independent children with the same process-group deadline as the managed worker.
    program = """
import json, shutil, sys
from pathlib import Path
from livepeer_tool_ffmpeg import regional, tool_app
request = json.load(sys.stdin)
source = Path(request.pop('source'))
def fetch(urls, directory, **options):
    return [Path(shutil.copyfile(source, directory / 'input'))]
regional.sdk.fetch_inputs = fetch
print(json.dumps(tool_app.handle('ffmpeg-masked-composite', request)['metadata']))
"""

    async def check():
        for index in range(2):
            (tmp_path / str(index)).mkdir()
        results = await asyncio.gather(*(run([sys.executable, "-c", program], json.dumps({
            "source": str(source), "params": params, "work_dir": str(tmp_path / str(index)),
        }).encode(), 300) for index in range(2)))
        for code, output in results:
            assert code == 0, output
            assert json.loads(output)["total_frames"] == 360

    asyncio.run(check())
