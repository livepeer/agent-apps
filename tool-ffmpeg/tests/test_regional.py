"""Exercise frame anchors, moving mattes and protected motion with real media."""

from __future__ import annotations

import json
import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from livepeer_tool_ffmpeg import tool_app
from livepeer_tool_ffmpeg.regional import _Layer, _Sampler, _render_layers, _schedule, sdk
from livepeer_tool_sdk import ToolError

WIDTH, HEIGHT, FPS = 128, 96, 24


def _ffmpeg(*args, **kwargs):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-filter_threads", "1", *args], check=True, **kwargs,
    )


def _write_video(path, frames, *, audio=False):
    # Lossless RGB keeps the assertions about protected regions independent of
    # the input encoder. The artefact still goes through the production encoder.
    fmt = "gray" if frames.ndim == 3 else "rgb24"
    args = [
        "-f", "rawvideo", "-pixel_format", fmt, "-video_size", f"{WIDTH}x{HEIGHT}",
        "-framerate", str(FPS), "-i", "pipe:0",
    ]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=700:sample_rate=48000", "-shortest", "-c:a", "aac"]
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


def test_feathering_and_protection_apply_over_overlapping_layers(tmp_path):
    base = np.full((1, HEIGHT, WIDTH, 3), 30, np.uint8)
    mask = np.zeros((1, HEIGHT, WIDTH), np.uint8)
    mask[:, 24:64, 24:96] = 255
    protection = np.zeros_like(mask)
    protection[:, 36:48, 36:48] = 255
    protection[:, 36:48, 60:72] = 128
    layers = [
        _Layer(0, range(1), _Sampler(np.full_like(base, value), mask, "nearest"), 6)
        for value in (190, 230)
    ]
    path = tmp_path / "output.raw"
    _render_layers(base, layers, protection, path)
    frame = np.frombuffer(path.read_bytes(), np.uint8).reshape(HEIGHT, WIDTH, 3)
    assert np.all(frame[40, 40] == 30)
    assert np.all(frame[40, 65] == 130)
    assert np.all(frame[40, 80] == 230)
    assert np.all(frame[40, 12] == 30)
    assert np.all((30 < frame[40, 24]) & (frame[40, 24] < 230))


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    tmp_path = tmp_path_factory.mktemp("regional-media")
    base = np.full((191, HEIGHT, WIDTH, 3), 24, np.uint8)
    protection = np.zeros((191, HEIGHT, WIDTH), np.uint8)
    for index in range(191):
        x = 40 + index % 8
        base[index, 30:46, x:x + 16] = [30, 110, 240]
        protection[index, 26:50, x - 4:x + 20] = 255
    replacement = np.full((166, HEIGHT, WIDTH, 3), 24, np.uint8)
    head_mask = np.zeros((166, HEIGHT, WIDTH), np.uint8)
    for index in range(166):
        x = 8 + index // 3
        replacement[index, 22:54, x:x + 20] = [20, 230, 40]
        head_mask[index, 22:54, x:x + 20] = 255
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
             "feather_px": 3, "time_map": head, "easing": "ease_in_out"},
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
    assert actual[60, 70:80, 15:24, 0].mean() > 210
    assert actual[121, 70:80, 15:24, 0].mean() < 50
    for index in range(len(base)):
        x = 40 + index % 8
        wanted = base[index, 33:43, x + 4:x + 12].astype(int)
        delivered = actual[index, 33:43, x + 4:x + 12].astype(int)
        assert np.abs(wanted - delivered).mean() < 10
    assert actual[61, 24:27, 20:40, 1].mean() < 50
    assert actual[159, 24:27, 60:80, 1].mean() < 50
    video, audio = _streams(path)
    assert video["avg_frame_rate"] == "24/1"
    assert abs(float(video["duration"]) - 191 / 24) < 0.001
    assert abs(float(audio["duration"]) - 191 / 24) < 0.03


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
    with pytest.raises(ToolError, match="span output frames"):
        tool_app.handle("ffmpeg-retime", {
            "params": {"source_url": "https://example.test/source", "time_map": _anchors((2, 0), (4, 2))},
            "work_dir": tmp_path,
        })
