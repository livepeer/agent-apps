"""ffprobe-info — probe a real clip, through the real ToolApp dispatch.

Only the download is faked (``sdk.fetch_inputs`` returns a local file); ffprobe
itself runs for real, like the concat-xfade tests. The dispatch test goes
through ``/run/ffprobe-info`` so a return shape the adapter cannot carry
(neither ``output`` nor ``passthrough_url`` — what sank the old tool-ffprobe
package) fails here rather than on the VM.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_ffmpeg.tools import _parse_fps, _shape_probe, ffprobe_info

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg + ffprobe on PATH",
)


def _make_clip(path: Path, *, seconds: float, audio: bool) -> Path:
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=24:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", "-y", str(path)]
    subprocess.run(args, check=True)
    return path


def _fetched(path: Path):
    return patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[path])


@needs_ffmpeg
def test_probes_duration_dimensions_and_audio(tmp_path):
    clip = _make_clip(tmp_path / "in.mp4", seconds=3, audio=True)
    with _fetched(clip):
        out = ffprobe_info({"source_url": "https://x/v.mp4"}, tmp_path, {})
    meta = out["metadata"]
    assert out["output"] == "probe.json"
    assert meta["duration_sec"] == pytest.approx(3.0, abs=0.1)
    assert (meta["width"], meta["height"]) == (320, 240)
    assert meta["fps"] == pytest.approx(24.0)
    assert meta["has_audio"] is True and meta["has_video"] is True
    # The output file is the full probe, and matches metadata.info.
    assert json.loads((tmp_path / "probe.json").read_text()) == meta["info"]


@needs_ffmpeg
def test_video_without_audio(tmp_path):
    clip = _make_clip(tmp_path / "in.mp4", seconds=2, audio=False)
    with _fetched(clip):
        meta = ffprobe_info({"video_url": "https://x/v.mp4"}, tmp_path, {})["metadata"]
    assert meta["has_audio"] is False
    assert meta["info"]["audio"] is None


@needs_ffmpeg
def test_not_a_media_file_is_a_400(tmp_path):
    junk = tmp_path / "junk"
    junk.write_bytes(b"this is not a media container" * 100)
    with _fetched(junk), pytest.raises(ToolError) as e:
        ffprobe_info({"source_url": "https://x/v.mp4"}, tmp_path, {})
    assert e.value.status == 400


def test_download_goes_through_the_guarded_fetch(tmp_path):
    """No remote read by ffprobe: the url only ever reaches sdk.fetch_inputs."""
    with patch(
        "livepeer_tool_ffmpeg.tools.sdk.fetch_inputs",
        side_effect=ToolError("refused: private address", status=400),
    ) as fetch, pytest.raises(ToolError, match="private address"):
        ffprobe_info({"source_url": "https://169.254.169.254/x.mp4"}, tmp_path, {})
    assert fetch.call_args.args[0] == ["https://169.254.169.254/x.mp4"]


@needs_ffmpeg
def test_dispatch_returns_a_shape_the_adapter_accepts(tmp_path, client, local_worker):
    clip = _make_clip(tmp_path / "in.mp4", seconds=2, audio=True)
    local_worker({"https://x/v.mp4": clip})
    resp = client.post(
        "/run/ffprobe-info",
        json={"params": {"source_url": "https://x/v.mp4"}, "work_dir": str(tmp_path), "auth": {}},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"] == "probe.json"
    assert Path(body["_output_abs_path"]).is_file()
    assert body["metadata"]["duration_sec"] == pytest.approx(2.0, abs=0.1)


@pytest.mark.parametrize(
    "rate,expected",
    [("30/1", 30.0), ("24000/1001", 23.976), ("25", 25.0), ("0/0", None), ("0/1", None), (None, None), ("x", None)],
)
def test_parse_fps(rate, expected):
    got = _parse_fps(rate)
    assert got == (pytest.approx(expected, abs=1e-3) if expected is not None else None)


def test_shape_falls_back_to_stream_duration_and_picks_first_of_each_kind():
    shaped = _shape_probe({
        "format": {"format_name": "matroska,webm"},
        "streams": [
            {"codec_type": "audio", "codec_name": "opus", "sample_rate": "48000", "channels": 2, "duration": "4.5"},
            {"codec_type": "audio", "codec_name": "aac"},
            {"codec_type": "video", "codec_name": "vp9", "width": 640, "height": 360, "r_frame_rate": "30/1"},
        ],
    })
    assert shaped["duration_sec"] == 4.5
    assert shaped["audio"] == {"codec_name": "opus", "sample_rate": 48000, "channels": 2}
    assert shaped["video"]["fps"] == 30.0
    assert shaped["has_audio"] is True


def _fake_ffprobe(stdout: str):
    return patch(
        "livepeer_tool_ffmpeg.tools.subprocess.run",
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=""),
    )


def test_ffprobe_reads_only_the_local_file_under_the_protocol_whitelist(tmp_path):
    local = tmp_path / "inputs" / "input-0"
    local.parent.mkdir()
    local.write_bytes(b"x")
    probe = json.dumps({"format": {"duration": "2.5"}, "streams": [{"codec_type": "audio"}]})
    with _fetched(local), _fake_ffprobe(probe) as run:
        ffprobe_info({"source_url": "https://example.com/v.mp4"}, tmp_path, {})
    argv = run.call_args.args[0]
    assert argv[0] == "ffprobe"
    i = argv.index("-protocol_whitelist")
    assert argv[i + 1] == "file,crypto,data"
    assert argv[-1] == str(local)
    assert not any("example.com" in a for a in argv)


@pytest.mark.parametrize(
    "probe",
    [{}, {"format": {"duration": "12.0"}, "streams": [{"codec_type": "subtitle"}]}],
    ids=["empty", "subtitle-only-with-duration"],
)
def test_no_audio_or_video_stream_is_a_400(tmp_path, probe):
    with _fetched(tmp_path / "in"), _fake_ffprobe(json.dumps(probe)), pytest.raises(ToolError) as e:
        ffprobe_info({"source_url": "https://x/v.mp4"}, tmp_path, {})
    assert e.value.status == 400


# ── maximum extent over the whole file (security: measured-input pricing) ────


def test_extent_short_format_duration_over_long_stream():
    shaped = _shape_probe({
        "format": {"duration": "2.0"},
        "streams": [
            {"codec_type": "video", "width": 640, "height": 360, "r_frame_rate": "30/1", "duration": "3600.0"},
            {"codec_type": "audio", "duration": "120"},
        ],
    })
    assert shaped["duration_sec"] == 2.0  # legacy meaning kept
    assert shaped["duration_max_sec"] == 3600.0
    assert (shaped["video_stream_count"], shaped["audio_stream_count"]) == (1, 1)


def test_extent_tiny_first_video_then_4k60():
    shaped = _shape_probe({
        "format": {"duration": "5"},
        "streams": [
            {"codec_type": "video", "width": 64, "height": 48, "r_frame_rate": "1/1"},
            {"codec_type": "video", "width": 3840, "height": 2160, "r_frame_rate": "60/1"},
        ],
    })
    assert shaped["video"]["width"] == 64 and shaped["video"]["fps"] == 1.0  # legacy: first stream
    assert shaped["video_stream_count"] == 2
    assert shaped["fps_max"] == 60.0
    assert (shaped["width_max"], shaped["height_max"]) == (3840, 2160)
    assert shaped["pixels_max"] == 3840 * 2160
    assert [s["fps"] for s in shaped["streams_summary"]] == [1.0, 60.0]


def test_extent_fps_takes_larger_of_r_and_avg_and_ignores_zero_zero():
    shaped = _shape_probe({
        "streams": [
            {"codec_type": "video", "width": 10, "height": 10, "r_frame_rate": "0/0", "avg_frame_rate": "0/0"},
            {"codec_type": "video", "width": 10, "height": 10, "r_frame_rate": "25/1", "avg_frame_rate": "50/1"},
        ],
    })
    assert shaped["fps_max"] == 50.0
    assert shaped["streams_summary"][0]["fps"] is None


def test_extent_nb_frames_bounds_a_missing_stream_duration():
    shaped = _shape_probe({
        "format": {"duration": "1"},
        "streams": [{"codec_type": "video", "width": 8, "height": 8, "avg_frame_rate": "24/1", "nb_frames": "2400"}],
    })
    assert shaped["duration_max_sec"] == 100.0


def test_extent_missing_and_garbage_fields_are_safe():
    shaped = _shape_probe({
        "format": {"duration": "N/A"},
        "streams": [
            {"codec_type": "audio", "duration": "nan"},
            {"codec_type": "video", "width": "x", "height": None, "r_frame_rate": "abc", "duration": "inf", "nb_frames": "N/A"},
            {"codec_type": "subtitle"},
        ],
    })
    assert shaped["duration_max_sec"] == 0.0
    assert shaped["fps_max"] is None
    assert shaped["pixels_max"] == 0
    assert (shaped["video_stream_count"], shaped["audio_stream_count"]) == (1, 1)
    empty = _shape_probe({})
    assert empty["duration_max_sec"] == 0.0 and empty["video_stream_count"] == 0 and empty["fps_max"] is None


@needs_ffmpeg
def test_extent_real_two_video_streams_reported_in_metadata(tmp_path):
    a = _make_clip(tmp_path / "a.mp4", seconds=1, audio=False)
    big = tmp_path / "b.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=60:duration=4",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(big)], check=True)
    both = tmp_path / "both.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(a), "-i", str(big), "-map", "0:v", "-map", "1:v",
                    "-c", "copy", "-y", str(both)], check=True)
    with _fetched(both):
        out = ffprobe_info({"source_url": "https://x/v.mkv"}, tmp_path, {})
    meta = out["metadata"]
    assert meta["video_stream_count"] == 2
    assert meta["fps_max"] == pytest.approx(60.0)
    assert (meta["width_max"], meta["height_max"]) == (1280, 720)
    assert meta["duration_max_sec"] >= 3.9
    assert meta["width"] == 320  # first stream, legacy
