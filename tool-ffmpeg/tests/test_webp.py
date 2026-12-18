"""Animated WebP output through the worker's HTTP entry point."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from livepeer_tool_ffmpeg import tool_app, tools
from livepeer_tool_sdk import ToolError, sdk

URL = "https://example.com/video.mp4"


@pytest.fixture(scope="module")
def webp_sources(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or " libwebp " not in subprocess.check_output(
        [ffmpeg, "-hide_banner", "-encoders"], text=True, timeout=10,
    ):
        message = "FFmpeg with the libwebp encoder is required"
        if os.environ.get("REQUIRE_REAL_TOOLS") == "1":
            pytest.fail(message)
        pytest.skip(message)

    root = tmp_path_factory.mktemp("webp")
    sources = {}
    for name, video, frames in (("moving", "testsrc2", 3), ("flat", "color", 3), ("single", "color", 1)):
        path = root / name
        subprocess.run([
            ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"{video}=s=96x64:r=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6",
            "-frames:v", str(frames), "-c:v", "libx264", "-c:a", "aac", "-f", "mp4", str(path),
        ], check=True, timeout=30)
        sources[name] = path
    for name, args in {
        "variable_rate": [
            "-f", "lavfi", "-i", "testsrc2=s=96x64:r=10:d=0.6",
            "-vf", "select='eq(n,0)+eq(n,2)+eq(n,5)'", "-fps_mode", "passthrough",
            "-c:v", "libx264", "-bf", "0", "-f", "mp4",
        ],
        "transparent": [
            "-f", "lavfi", "-i", "color=black@0:s=96x64:r=5:d=0.4,format=rgba,"
            "drawbox=x=0:y=0:w=96:h=64:color=red:t=fill:replace=1:enable='eq(n,0)',setsar=2",
            "-c:v", "png", "-f", "mov",
        ],
        "bt709": [
            "-f", "lavfi", "-i", "color=green:s=96x64:r=5:d=0.4",
            "-vf", "scale=in_color_matrix=bt601:out_color_matrix=bt709",
            "-colorspace", "bt709", "-c:v", "libx264", "-f", "mp4",
        ],
        "audio": ["-f", "lavfi", "-i", "sine=duration=0.4", "-c:a", "aac", "-f", "mp4"],
    }.items():
        path = root / name
        subprocess.run([ffmpeg, "-v", "error", *args, str(path)], check=True, timeout=30)
        sources[name] = path
    for name, args in {
        "alpha_vp8": ["-i", str(sources["transparent"]), "-c:v", "libvpx", "-auto-alt-ref", "0", "-f", "webm"],
        "alpha_vp9": ["-i", str(sources["transparent"]), "-c:v", "libvpx-vp9", "-f", "webm"],
        "rotated": ["-display_rotation:v:0", "90", "-i", str(sources["transparent"]), "-c", "copy", "-f", "mov"],
    }.items():
        path = root / name
        subprocess.run([ffmpeg, "-v", "error", *args, str(path)], check=True, timeout=30)
        sources[name] = path
    return sources


@pytest.mark.parametrize(("source", "params", "loop", "durations"), [
    ("variable_rate", {"source_url": URL}, 0, [200, 300, 100]),
    ("moving", {"source_url": URL, "loop": 0}, 0, [200, 200, 200]),
    ("moving", {"video_url": URL, "loop": 3}, 3, [200, 200, 200]),
    ("flat", {"source_url": URL, "loop": 65535}, 65535, [200, 200, 200]),
])
def test_webp_animation(client, local_worker, webp_sources, tmp_path, source, params, loop, durations):
    from PIL import Image, ImageSequence

    local_worker({URL: webp_sources[source]})
    response = client.post("/run/ffmpeg-webp", json={"params": params, "work_dir": str(tmp_path)})
    assert response.status_code == 200, response.text
    result = response.json()
    path = tmp_path / "out.webp"
    assert Path(result["_output_abs_path"]) == path
    assert result["output"] == path.name
    assert result["metadata"] == {"format": "webp", "loop": loop, "size_bytes": path.stat().st_size}

    with Image.open(path) as image:
        assert image.format == "WEBP"
        assert image.size == (96, 64)
        assert image.n_frames == 3
        assert image.info["loop"] == loop
        frames = [(frame.tobytes(), frame.info["duration"]) for frame in ImageSequence.Iterator(image)]
        assert image.info["timestamp"] + image.info["duration"] == sum(durations)
    assert [duration for _, duration in frames] == durations
    assert (frames[0][0] != frames[-1][0]) == (source != "flat")


@pytest.mark.parametrize(("source", "size"), [
    ("transparent", (192, 64)),
    ("alpha_vp8", (192, 64)),
    ("alpha_vp9", (192, 64)),
    ("rotated", (64, 192)),
    ("bt709", (96, 64)),
])
def test_webp_preserves_video_appearance(client, local_worker, webp_sources, tmp_path, source, size):
    from PIL import Image

    local_worker({URL: webp_sources[source]})
    response = client.post("/run/ffmpeg-webp", json={"params": {"source_url": URL}, "work_dir": str(tmp_path)})
    assert response.status_code == 200, response.text
    with Image.open(response.json()["_output_abs_path"]) as image:
        assert image.size == size
        if source != "bt709":
            assert image.getpixel((15, 15))[3] == 255
            image.seek(1)
            assert image.getpixel((15, 15))[3] == 0
        else:
            assert image.getpixel((15, 15))[:3] == pytest.approx((0, 125, 0), abs=6)


@pytest.mark.parametrize(("source", "error"), [
    ("single", "at least two video frames"),
    ("audio", "no video stream"),
])
def test_webp_rejects_non_animated_source(client, local_worker, webp_sources, tmp_path, source, error):
    local_worker({URL: webp_sources[source]})
    response = client.post("/run/ffmpeg-webp", json={"params": {"source_url": URL}, "work_dir": str(tmp_path)})
    assert response.status_code == 400, response.text
    assert error in response.json()["error"]


@pytest.mark.parametrize("managed", [False, True])
def test_webp_rejects_output_cut_short_by_size_limit(webp_sources, tmp_path, monkeypatch, managed):
    monkeypatch.setattr(sdk, "fetch_inputs", lambda *_: [webp_sources["moving"]])
    monkeypatch.delenv("LIVEPEER_TOOL_MAX_ARTIFACT_BYTES", raising=False)
    if managed:
        monkeypatch.setenv("LIVEPEER_TOOL_MAX_ARTIFACT_BYTES", "512")
    else:
        monkeypatch.setattr(tools, "_WEBP_MAX_ARTIFACT_BYTES", 512)
    with pytest.raises(ToolError, match="maximum artifact size") as error:
        tool_app.handle("ffmpeg-webp", {"params": {"source_url": URL}, "work_dir": str(tmp_path)})
    assert error.value.status == 413


@pytest.mark.parametrize(("max_side", "max_pixels", "size"), [
    (120, 16384, (120, 40)),
    (256, 3072, (96, 32)),
])
def test_webp_bounds_square_pixel_frames(webp_sources, tmp_path, monkeypatch, max_side, max_pixels, size):
    from PIL import Image

    monkeypatch.setattr(sdk, "fetch_inputs", lambda *_: [webp_sources["transparent"]])
    monkeypatch.setattr(tools, "_WEBP_MAX_SIDE", max_side)
    monkeypatch.setattr(tools, "_WEBP_MAX_FRAME_PIXELS", max_pixels)
    result = tool_app.handle("ffmpeg-webp", {"params": {"source_url": URL}, "work_dir": str(tmp_path)})
    with Image.open(result["_output_abs_path"]) as image:
        assert image.n_frames == 2
        assert image.size == size


@pytest.mark.parametrize("loop", [-1, 65536, 1.5, True, "3", None])
def test_webp_rejects_invalid_loop(client, local_worker, tmp_path, loop):
    local_worker({})
    response = client.post(
        "/run/ffmpeg-webp", json={"params": {"source_url": URL, "loop": loop}, "work_dir": str(tmp_path)},
    )
    assert response.status_code == 400, response.text
    assert "param 'loop'" in response.json()["error"]
