"""Render output-contract fixtures through the worker's HTTP entry point."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
        message = "ffmpeg and ffprobe are required to render and probe fixtures"
        if os.environ.get("REQUIRE_REAL_TOOLS") == "1":
            pytest.fail(message)
        pytest.skip(message)

    # Match the SDK's extensionless download paths.
    root = tmp_path_factory.mktemp("media")
    long_video = ["-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=5"]
    short_video = ["-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=2"]
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
    blue_image = ["-f", "lavfi", "-i", "color=blue:s=160x90", "-frames:v", "1"]
    av_codecs = ["-c:v", "libx264", "-c:a", "aac"]
    crop_video = ["-f", "lavfi", "-i", "testsrc2=s=746x422:r=10:d=1"]
    crop_preview = ["-f", "lavfi", "-i", "color=s=320x180:r=10:d=1"]
    fixtures = {
        "long.mp4": [*long_video, *tone, *av_codecs, "-f", "mp4"],
        "short.mp4": [*short_video, "-c:v", "libx264", "-f", "mp4"],
        "slow.mp4": [
            "-f", "lavfi", "-i", "testsrc2=s=160x90:r=1:d=2",
            "-c:v", "libx264", "-f", "mp4",
        ],
        "still": [*blue_image, "-c:v", "png", "-f", "image2", "-update", "1"],
        "music.wav": [
            "-f", "lavfi", "-i", "sine=frequency=880:duration=3", "-f", "wav",
        ],
        "recording.mkv": [*long_video, *tone, *av_codecs, "-f", "matroska", "-live", "1"],
        "delayed.mp4": ["-itsoffset", "2", *long_video, *tone, *av_codecs, "-f", "mp4"],
        "still.gif": [*blue_image, "-f", "gif"],
        "slow.ts": [
            "-f", "lavfi", "-i", "testsrc2=s=160x90:r=1:d=5",
            *tone, *av_codecs, "-f", "mpegts",
        ],
        "delayed.ts": ["-itsoffset", "2", *long_video, *tone, *av_codecs, "-f", "mpegts"],
        "jpeg-stream": [*short_video, "-c:v", "mjpeg", "-f", "mjpeg"],
        "icon": [*blue_image, "-c:v", "png", "-pix_fmt", "rgba", "-f", "ico"],
        "high.mp4": [
            "-f", "lavfi", "-i", "testsrc2=s=160x90:r=240:d=1",
            "-c:v", "libx264", "-video_track_timescale", "240", "-f", "mp4",
        ],
        "multi-track.mp4": [
            *crop_preview, *crop_video, *tone, "-map", "0:v", "-map", "1:v", "-map", "2:a",
            "-disposition:v:0", "0", "-disposition:v:1", "default", *av_codecs, "-f", "mp4",
        ],
        "rotated.mp4": [
            *crop_video, "-c:v", "libx264", "-bsf:v",
            "h264_metadata=display_orientation=insert:rotate=90", "-f", "mp4",
        ],
        "anamorphic.mp4": [*crop_video, *tone, "-vf", "setsar=32/27", *av_codecs, "-f", "mp4"],
        "empty.avi": [*crop_preview, *tone, "-frames:v", "0", "-c:v", "copy", "-c:a", "pcm_s16le", "-f", "avi"],
        "cover.m4a": [
            *crop_preview, *tone, "-frames:v", "1", "-c:v", "mjpeg", "-c:a", "aac",
            "-disposition:v", "attached_pic", "-f", "mp4",
        ],
    }
    paths = {}
    for i, (name, args) in enumerate(fixtures.items()):
        path = root / f"input-{i}"
        subprocess.run(["ffmpeg", "-v", "error", *args, str(path)], check=True, timeout=30)
        paths[f"https://example.com/{name}"] = path
    return paths


def _probe_streams(path):
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        text=True, timeout=30,
    )
    return json.loads(probe)["streams"]


def _tile_pixels(path, at, x=0, y=0):
    pixels = subprocess.check_output([
        "ffmpeg", "-v", "error", "-ss", str(at), "-i", str(path),
        "-vf", f"crop=160:90:{x}:{y},scale=16:9", "-frames:v", "1",
        "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ], timeout=30)
    assert len(pixels) == 16 * 9
    return pixels


@pytest.fixture
def render(tmp_path, client, local_worker, media):
    def run(tool, **params):
        local_worker(media)
        response = client.post(
            f"/run/{tool}", json={"params": params, "work_dir": str(tmp_path), "auth": {}},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"output", "metadata", "_output_abs_path"}
        assert body["output"] == "out.mp4"
        path = Path(body["_output_abs_path"])
        assert path == tmp_path.resolve() / body["output"]
        assert body["metadata"]["size_bytes"] == path.stat().st_size
        streams = {stream["codec_type"]: stream for stream in _probe_streams(path)}
        return body["metadata"], streams

    return run


@pytest.mark.parametrize(("video", "mode", "fill", "shortest", "duration"), [
    ("long.mp4", "mix", "pad", True, 5),
    ("long.mp4", "mix", "loop", False, 5),
    ("long.mp4", "mix", "none", True, 2),
    ("recording.mkv", "mix", "pad", True, 5),
    ("slow.ts", "mix", "pad", True, 5),
    ("slow.ts", "mix", "loop", False, 5),
    ("delayed.ts", "replace", "pad", True, 5),
])
def test_mux_duration(render, video, mode, fill, shortest, duration):
    metadata, streams = render(
        "ffmpeg-mux", video_url=f"https://example.com/{video}",
        audio_url="https://example.com/music.wav", audio_mode=mode,
        audio_fill=fill, shortest=shortest,
    )
    assert metadata["audio_mode"] == mode
    assert metadata["audio_fill"] == fill
    assert metadata["shortest"] is shortest
    assert float(streams["video"]["duration"]) == pytest.approx(duration, abs=0.05)
    assert float(streams["audio"]["duration"]) == pytest.approx(duration, abs=0.05)
    if fill != "none":
        assert int(streams["video"]["nb_frames"]) == (5 if video == "slow.ts" else 125)


@pytest.mark.parametrize(("names", "columns", "duration", "size"), [
    (["long.mp4", "short.mp4"], 2, 2, (320, 90)),
    (["still", "slow.mp4", "long.mp4"], 2, 2, (320, 180)),
    (["long.mp4", "short.mp4"], 3, 2, (480, 90)),
    (["long.mp4", "slow.mp4"], 2, 2, (320, 90)),
    (["still", "still"], 2, 1, (320, 90)),
    (["delayed.mp4", "short.mp4", "still.gif"], 2, 2, (320, 180)),
    (["jpeg-stream", "still"], 2, 2, (320, 90)),
    (["icon", "short.mp4"], 2, 2, (320, 90)),
])
def test_grid_duration(render, names, columns, duration, size):
    metadata, streams = render(
        "ffmpeg-grid", items=[f"https://example.com/{name}" for name in names],
        columns=columns, tile_width=160,
    )
    assert metadata["item_count"] == len(names)
    assert metadata["columns"] == columns
    video = streams["video"]
    assert (video["width"], video["height"]) == size
    assert float(video["duration"]) == pytest.approx(duration, abs=0.04)


def test_grid_preserves_high_frame_rate(render):
    _, streams = render(
        "ffmpeg-grid", items=["https://example.com/high.mp4", "https://example.com/short.mp4"],
        tile_width=160,
    )
    assert int(streams["video"]["nb_frames"]) == 240
    assert float(streams["video"]["duration"]) == pytest.approx(1)


def test_grid_holds_still_and_blank_tiles(render, tmp_path):
    render(
        "ffmpeg-grid", items=[
            "https://example.com/still", "https://example.com/short.mp4",
            "https://example.com/long.mp4",
        ],
        tile_width=160, background="white",
    )
    output = tmp_path / "out.mp4"
    first, later = [_tile_pixels(output, at) for at in (0, 1.8)]
    center = len(first) // 2
    assert 16 < first[center] < 64
    assert max(abs(a - b) for a, b in zip(first, later)) <= 4
    assert _tile_pixels(output, 1.8, x=160, y=90)[center] > 235


def test_grid_uses_animation_track_from_avif(render, media, monkeypatch, tmp_path):
    if os.environ.get("REQUIRE_REAL_TOOLS") != "1":
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True, timeout=30)
        if "libaom-av1" not in encoders:
            pytest.skip("libaom-av1 is required to generate the animated AVIF")

    animation = tmp_path / "animation"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=2",
        "-c:v", "libaom-av1", "-cpu-used", "8", "-f", "avif", str(animation),
    ], check=True, timeout=30)
    frames = sorted(int(stream["nb_frames"]) for stream in _probe_streams(animation))
    assert frames == [1, 50]
    url = "https://example.com/animation"
    monkeypatch.setitem(media, url, animation)

    _, streams = render("ffmpeg-grid", items=[url, "https://example.com/long.mp4"], tile_width=160)
    assert float(streams["video"]["duration"]) == pytest.approx(2)
    first, later = [_tile_pixels(tmp_path / "out.mp4", at) for at in (0, 1)]
    assert max(abs(a - b) for a, b in zip(first, later)) > 16


@pytest.mark.parametrize("crop", [{}, {"crop": "center-crop"}], ids=["default", "center-crop"])
def test_twitter_export_dimensions(render, crop):
    metadata, streams = render(
        "ffmpeg-export", source_url="https://example.com/short.mp4", preset="twitter", **crop,
    )
    assert metadata["preset"] == "twitter"
    assert metadata["crop"] == crop.get("crop", "letterbox")
    video = streams["video"]
    assert (video["width"], video["height"]) == (1200, 674)
    assert (metadata["width"], metadata["height"]) == (video["width"], video["height"])


@pytest.mark.parametrize("source,params,size,aspect,sar", [
    ("multi-track.mp4", {"aspect": "7:5"}, (590, 422), "7:5", "1:1"),
    ("multi-track.mp4", {"width": 704, "height": 400}, (704, 400), "704:400", "1:1"),
    ("rotated.mp4", {"width": 400, "height": 704}, (400, 704), "400:704", "1:1"),
    ("anamorphic.mp4", {"aspect": "7:5"}, (498, 422), "7:5", "32:27"),
])
def test_reframe_custom_crop_output(render, source, params, size, aspect, sar):
    metadata, streams = render(
        "ffmpeg-reframe", video_url=f"https://example.com/{source}", bias="right", **params,
    )
    assert {k: v for k, v in metadata.items() if k != "size_bytes"} == {
        "format": "mp4", "aspect": aspect, "bias": "right", "fill": "crop",
    }
    video = streams["video"]
    assert (video["width"], video["height"]) == size
    assert (video["codec_name"], video["pix_fmt"], video["sample_aspect_ratio"]) == ("h264", "yuv420p", sar)
    if source == "rotated.mp4":
        assert "audio" not in streams
    else:
        assert streams["audio"]["codec_name"] == "aac"


@pytest.mark.parametrize("source,params,error", [
    ("multi-track.mp4", {"aspect": "1:1000"}, "aspect produces a 0x422 crop"),
    ("multi-track.mp4", {"width": 748, "height": 400}, "exceeds the source frame 746x422"),
    ("rotated.mp4", {"width": 704, "height": 400}, "exceeds the source frame 422x746"),
    ("empty.avi", {"aspect": "7:5"}, "could not read a video frame"),
    ("cover.m4a", {"aspect": "7:5"}, "could not read a video frame"),
])
def test_reframe_rejects_invalid_crop_geometry(tmp_path, client, local_worker, media, source, params, error):
    local_worker(media)
    response = client.post(
        "/run/ffmpeg-reframe",
        json={"params": {"source_url": f"https://example.com/{source}", **params}, "work_dir": str(tmp_path)},
    )
    assert response.status_code == 400, response.text
    assert error in response.json()["error"]
