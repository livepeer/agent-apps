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
        "one-frame.mp4": [*short_video, "-frames:v", "1", "-c:v", "libx264", "-f", "mp4"],
        "one-frame.mkv": [*short_video, "-frames:v", "1", "-c:v", "libx264", "-f", "matroska"],
        "two-frames.mp4": [
            "-itsoffset", "0.04", *short_video, *tone, "-frames:v", "2", *av_codecs, "-f", "mp4",
        ],
        "two-frames.mkv": [*short_video, "-frames:v", "2", "-c:v", "libx264", "-f", "matroska"],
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
    def run(tool, *, filename="out.mp4", **params):
        local_worker(media)
        response = client.post(
            f"/run/{tool}", json={"params": params, "work_dir": str(tmp_path), "auth": {}},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"output", "metadata", "_output_abs_path"}
        assert body["output"] == filename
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


@pytest.mark.parametrize("name", ["two-frames.mp4", "two-frames.mkv"])
def test_gif_export_preserves_two_frames(render, name):
    metadata, streams = render(
        "ffmpeg-export", source_url=f"https://example.com/{name}", preset="gif", filename="out.gif",
    )
    assert list(streams) == ["video"]
    video = streams["video"]
    assert video["nb_frames"] == "2"
    assert (video["width"], video["height"]) == (160, 90)
    assert (metadata["format"], metadata["preset"]) == ("gif", "gif")
    assert (metadata["width"], metadata["height"]) == (160, 90)
    assert metadata["fps"] == 15


def test_gif_export_uses_automatically_selected_video(render, tmp_path):
    from PIL import Image

    render(
        "ffmpeg-export", source_url="https://example.com/multi-track.mp4", preset="gif",
        gif_max_side=800, filename="out.gif",
    )
    with Image.open(tmp_path / "out.gif") as gif:
        assert gif.size == (746, 422)
        assert gif.convert("RGB").getbbox() == (0, 0, *gif.size)


@pytest.mark.parametrize(("name", "options", "error"), [
    ("still.gif", {}, "GIF export requires an animated source"),
    ("one-frame.mp4", {"gif_fps": 50}, "GIF export requires an animated source"),
    ("one-frame.mkv", {"gif_fps": 50}, "GIF export requires an animated source"),
    ("two-frames.mp4", {"gif_fps": 10}, "GIF export needs enough video for at least two frames at 10 fps"),
    ("music.wav", {}, "the source has no video stream"),
])
def test_gif_export_rejects_non_animated_output(tmp_path, client, local_worker, media, name, options, error):
    local_worker(media)
    response = client.post("/run/ffmpeg-export", json={
        "params": {"source_url": f"https://example.com/{name}", "preset": "gif", **options},
        "work_dir": str(tmp_path),
    })
    assert response.status_code == 400, response.text
    assert response.json()["error"] == error


@pytest.mark.parametrize(("field", "value"), [
    ("gif_fps", 0), ("gif_fps", 51), ("gif_fps", 12.5),
    ("gif_max_side", 0), ("gif_max_side", 1921), ("gif_max_side", True),
])
def test_gif_export_validates_options(client, tmp_path, field, value):
    response = client.post("/run/ffmpeg-export", json={
        "params": {"preset": "gif", field: value}, "work_dir": str(tmp_path),
    })
    assert response.status_code == 400
    assert f"param '{field}'" in response.json()["error"]


@pytest.mark.parametrize(("setting", "limit", "error"), [
    ("_GIF_MAX_ARTIFACT_BYTES", 4096, "GIF export reached the artifact size limit"),
    ("_MAX_RENDER_PIXEL_FRAMES", 160 * 90 * 2 * 2, "GIF render is too large"),
])
def test_gif_export_enforces_render_limits(tmp_path, media, monkeypatch, setting, limit, error):
    from livepeer_tool_ffmpeg import tool_app, tools
    from livepeer_tool_sdk import ToolError, sdk

    url = "https://example.com/short.mp4"
    monkeypatch.setattr(sdk, "fetch_inputs", lambda urls, work_dir: [media[url]])
    monkeypatch.setattr(tools, setting, limit)
    run_ffmpeg = sdk.run_ffmpeg
    written = []

    def measure(args, **kwargs):
        try:
            return run_ffmpeg(args, **kwargs)
        finally:
            if "max_file_bytes" in kwargs:
                written.append(Path(args[-1]).stat().st_size)

    monkeypatch.setattr(sdk, "run_ffmpeg", measure)
    with pytest.raises(ToolError, match=error) as exc:
        tool_app.handle("ffmpeg-export", {
            "params": {"source_url": url, "preset": "gif"}, "work_dir": str(tmp_path),
        })
    assert exc.value.status == 413
    if setting == "_GIF_MAX_ARTIFACT_BYTES":
        assert written == [limit]
    assert not list(tmp_path.iterdir())


def test_gif_export_pads_smaller_frames_without_upscaling(render, media, monkeypatch, tmp_path):
    from PIL import Image

    source = tmp_path / "changing.ts"
    with source.open("wb") as stream:
        for offset, size in enumerate(("640x360", "160x90")):
            segment = subprocess.check_output([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=white:s={size}:r=15:d=1",
                "-c:v", "libx264", "-output_ts_offset", str(offset), "-f", "mpegts", "-",
            ], timeout=30)
            stream.write(segment)
    url = "https://example.com/changing.ts"
    monkeypatch.setitem(media, url, source)
    render("ffmpeg-export", source_url=url, preset="gif", filename="out.gif")
    with Image.open(tmp_path / "out.gif") as gif:
        assert gif.size == (480, 270)
        assert gif.convert("L").getbbox() == (0, 0, 480, 270)
        gif.seek(gif.n_frames - 1)
        assert gif.convert("L").getbbox() == (160, 90, 320, 180)


@pytest.mark.parametrize(("orientation", "coded_size", "sar", "max_side", "size"), [
    ("stream", "320x240", "2/1", 480, (180, 480)),
    ("frame", "320x240", "2/1", 480, (180, 480)),
    ("frame", "320x240", "2/1", 800, (240, 640)),
    ("frame", "240x240", "2/1", 480, (240, 480)),
    ("frame", "320x240", "1/2", 480, (240, 160)),
])
def test_gif_export_fills_rotated_anamorphic_canvas(
    render, media, monkeypatch, tmp_path, orientation, coded_size, sar, max_side, size,
):
    from PIL import Image

    source = tmp_path / "wide.mp4"
    rotated = tmp_path / "rotated.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=white:s={coded_size}:r=15:d=1",
        "-vf", f"setsar={sar}", "-c:v", "libx264", str(source),
    ], check=True, timeout=30)
    input_args = ["-display_rotation", "90"] if orientation == "stream" else []
    output_args = ["-bsf:v", "h264_metadata=display_orientation=insert:rotate=90"] if orientation == "frame" else []
    subprocess.run([
        "ffmpeg", "-v", "error", *input_args, "-i", str(source), "-c", "copy", *output_args, str(rotated),
    ], check=True, timeout=30)
    url = "https://example.com/rotated.mp4"
    monkeypatch.setitem(media, url, rotated)
    render("ffmpeg-export", source_url=url, preset="gif", filename="out.gif", gif_max_side=max_side)
    with Image.open(tmp_path / "out.gif") as gif:
        assert gif.size == size
        assert gif.convert("L").getbbox() == (0, 0, *size)
