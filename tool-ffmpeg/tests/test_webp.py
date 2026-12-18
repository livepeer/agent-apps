"""Animated WebP output through the worker's HTTP entry point."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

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
    return sources


@pytest.mark.parametrize(("source", "params", "loop"), [
    ("moving", {"source_url": URL}, 0),
    ("moving", {"source_url": URL, "loop": 0}, 0),
    ("moving", {"video_url": URL, "loop": 3}, 3),
    ("flat", {"source_url": URL, "loop": 65535}, 65535),
])
def test_webp_animation(client, local_worker, webp_sources, tmp_path, source, params, loop):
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
    assert [duration for _, duration in frames] == [200, 200, 200]
    assert (frames[0][0] != frames[-1][0]) == (source == "moving")


def test_webp_rejects_single_frame(client, local_worker, webp_sources, tmp_path):
    local_worker({URL: webp_sources["single"]})
    response = client.post("/run/ffmpeg-webp", json={"params": {"source_url": URL}, "work_dir": str(tmp_path)})
    assert response.status_code == 400, response.text
    assert "at least two video frames" in response.json()["error"]


@pytest.mark.parametrize("loop", [-1, 65536, 1.5, True, "3", None])
def test_webp_rejects_invalid_loop(client, local_worker, tmp_path, loop):
    local_worker({})
    response = client.post(
        "/run/ffmpeg-webp", json={"params": {"source_url": URL, "loop": loop}, "work_dir": str(tmp_path)},
    )
    assert response.status_code == 400, response.text
    assert "param 'loop'" in response.json()["error"]
