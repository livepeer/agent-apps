"""ffmpeg-last-frame: the FINAL decoded frame, at full source resolution, as a
PNG — the still that seeds a same-model continuation (LPA-436 / LPA-505).

Only the download is faked (``sdk.fetch_inputs`` returns a local file); ffmpeg
and ffprobe run for real, and the PNG's pixels are decoded, so a colour proves
which frame was grabbed. The dispatch tests go through the real ToolApp and
``/run/ffmpeg-last-frame``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_ffmpeg.tools import ffmpeg_last_frame

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg + ffprobe on PATH",
)
pytestmark = needs_ffmpeg

RED, LIME, WHITE = (255, 0, 0), (0, 255, 0), (255, 255, 255)
URL = "https://x/v.mp4"


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _fetched(path: Path):
    return patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[path])


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)["streams"][0]


def _centre(png: Path) -> tuple[int, int, tuple[int, int, int]]:
    s = _probe(png)
    w, h = int(s["width"]), int(s["height"])
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(png), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True,
    ).stdout
    i = ((h // 2) * w + w // 2) * 3
    return w, h, (raw[i], raw[i + 1], raw[i + 2])


def _close(c, want, tol=40) -> bool:
    return all(abs(a - b) <= tol for a, b in zip(c, want))


@pytest.fixture(scope="module")
def one_odd_frame(tmp_path_factory) -> Path:
    """25 red frames then ONE lime frame, 1280x720 @ 25 fps, one keyframe.
    Only the true final frame is lime: a grab one frame early decodes red."""
    out = tmp_path_factory.mktemp("lf") / "odd.mp4"
    _ff("-f", "lavfi", "-i", "color=c=red:size=1280x720:rate=25:duration=1",
        "-f", "lavfi", "-i", "color=c=lime:size=1280x720:rate=25:duration=0.04",
        "-filter_complex", "[0][1]concat=n=2:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "250", "-pix_fmt", "yuv420p", str(out))
    return out


@pytest.fixture(scope="module")
def long_gop(tmp_path_factory) -> Path:
    """6 s with audio, red for 5 s then white, keyframes only every 10 s, so
    the last frame sits far from any keyframe."""
    out = tmp_path_factory.mktemp("lf") / "gop.mp4"
    _ff("-f", "lavfi", "-i", "color=c=red:size=640x360:rate=24:duration=5",
        "-f", "lavfi", "-i", "color=c=white:size=640x360:rate=24:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-filter_complex", "[0][1]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "240", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(out))
    return out


@pytest.fixture(scope="module")
def anamorphic(tmp_path_factory) -> Path:
    """720x480 stored with SAR 32:27 — displays as 853x480 (16:9)."""
    out = tmp_path_factory.mktemp("lf") / "sar.mp4"
    _ff("-f", "lavfi", "-i", "color=c=white:size=720x480:rate=25:duration=1",
        "-vf", "setsar=32/27", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out))
    return out


def test_is_the_true_final_frame_not_one_early(one_odd_frame, tmp_path):
    with _fetched(one_odd_frame):
        res = ffmpeg_last_frame({"source_url": URL}, tmp_path, {})
    _, _, colour = _centre(tmp_path / res["output"])
    assert _close(colour, LIME), colour


def test_keeps_full_source_resolution_and_reports_the_source(one_odd_frame, tmp_path):
    with _fetched(one_odd_frame):
        res = ffmpeg_last_frame({"source_url": URL}, tmp_path, {})
    assert res["output"] == "last-frame.png"
    w, h, _ = _centre(tmp_path / res["output"])
    assert (w, h) == (1280, 720)
    md = res["metadata"]
    assert md["format"] == "png"
    assert (md["width"], md["height"]) == (1280, 720)
    assert (md["source_width"], md["source_height"]) == (1280, 720)
    assert md["source_duration"] == pytest.approx(1.04, abs=0.05)
    assert md["source_fps"] == pytest.approx(25.0)
    assert md["size_bytes"] > 0


def test_last_frame_far_from_a_keyframe_with_audio(long_gop, tmp_path):
    with _fetched(long_gop):
        res = ffmpeg_last_frame({"source_url": URL}, tmp_path, {})
    _, _, colour = _centre(tmp_path / res["output"])
    assert _close(colour, WHITE), colour


def test_anamorphic_source_is_squared_to_display_aspect(anamorphic, tmp_path):
    with _fetched(anamorphic):
        res = ffmpeg_last_frame({"source_url": URL}, tmp_path, {})
    s = _probe(tmp_path / res["output"])
    assert int(s["height"]) == 480 and abs(int(s["width"]) - 853) <= 1
    assert s.get("sample_aspect_ratio", "1:1") in ("1:1", "0:1")


def test_audio_only_source_is_a_400(tmp_path):
    audio = tmp_path / "a.m4a"
    _ff("-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-c:a", "aac", str(audio))
    with _fetched(audio), pytest.raises(ToolError) as e:
        ffmpeg_last_frame({"source_url": URL}, tmp_path, {})
    assert e.value.status == 400 and "no video stream" in e.value.message


def test_dispatch_through_the_server(one_odd_frame, tmp_path, client, local_worker):
    local_worker({URL: one_odd_frame})
    r = client.post("/run/ffmpeg-last-frame", json={
        "params": {"source_url": URL}, "work_dir": str(tmp_path),
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("output") or body.get("passthrough_url"), body


def test_missing_source_is_a_400_on_the_wire(tmp_path, client):
    r = client.post("/run/ffmpeg-last-frame", json={"params": {}, "work_dir": str(tmp_path)})
    assert r.status_code == 400
