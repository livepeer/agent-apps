"""ffmpeg-trim whole-clip fast path (LPA-341).

A window that starts at 0 and reaches the end of the source keeps every frame, so the
libx264 re-encode (minutes at 1080p on the tool VM, past Livepeer Node's 60 s header
timeout) is replaced by a stream copy. Any real cut still re-encodes, frame-accurately.
These tests run the real ffmpeg on small synthetic clips.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk import sdk
from livepeer_tool_ffmpeg import tools
from livepeer_tool_ffmpeg.tools import ffmpeg_trim

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs the ffmpeg binary")


def _make_clip(path: Path, seconds: float = 2.0, *, audio: bool = True, vcodec: str = "libx264") -> Path:
    args = ["ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}"]
    if vcodec == "libx264":
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    else:
        args += ["-c:v", vcodec]
    if audio:
        args += ["-c:a", "aac", "-b:a", "128k"]
    args.append(str(path))
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    return path


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout
    return json.loads(out)


def _trim(tmp_path: Path, src: Path, **window) -> tuple[dict, list[list[str]]]:
    """Run ffmpeg_trim on a local file, recording every ffmpeg invocation."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    calls: list[list[str]] = []
    real = sdk.run_ffmpeg

    def recording(args, *, timeout_s=300.0):
        calls.append(list(args))
        return real(args, timeout_s=timeout_s)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[src]), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=recording):
        out = ffmpeg_trim(params={"source_url": "https://x/v.mp4", **window}, work_dir=work, auth={})
    return out, calls


def _reencoded(calls: list[list[str]]) -> bool:
    return any("libx264" in c for c in calls)


@needs_ffmpeg
@pytest.mark.parametrize("window", [
    {"start_sec": 0, "end_sec": "exact"},       # the probed duration itself
    {"start_sec": 0, "end_sec": 30},            # past the end
    {"start_sec": 0, "duration_sec": "exact"},
    {"start_sec": 0.0, "duration_sec": 180},    # LPA-341's 180 s request on a shorter clip
])
def test_whole_clip_window_is_a_stream_copy(tmp_path, window):
    src = _make_clip(tmp_path / "src.mp4", seconds=2.0)
    exact = float(_probe(src)["format"]["duration"])
    window = {k: exact if v == "exact" else v for k, v in window.items()}
    out, calls = _trim(tmp_path, src, **window)
    assert not _reencoded(calls), calls
    assert out["metadata"]["trim_mode"] == "copy" and out["metadata"]["format"] == "mp4"
    p = _probe(tmp_path / "work" / "out.mp4")
    v = next(s for s in p["streams"] if s["codec_type"] == "video")
    a = next(s for s in p["streams"] if s["codec_type"] == "audio")
    assert v["codec_name"] == "h264" and a["codec_name"] == "aac"
    assert float(p["format"]["duration"]) == pytest.approx(float(_probe(src)["format"]["duration"]), abs=0.05)


@needs_ffmpeg
def test_silent_clip_is_copied_too(tmp_path):
    src = _make_clip(tmp_path / "src.mp4", seconds=2.0, audio=False)
    out, calls = _trim(tmp_path, src, start_sec=0, end_sec=10)
    assert not _reencoded(calls) and out["metadata"]["trim_mode"] == "copy"


@needs_ffmpeg
@pytest.mark.parametrize("window", [
    {"start_sec": 0.5, "end_sec": 30},          # cuts the head
    {"start_sec": 0, "end_sec": 1.0},           # cuts the tail
    {"start_sec": 0, "duration_sec": 1.9},      # a few frames short of the end
])
def test_a_real_cut_still_reencodes(tmp_path, window):
    src = _make_clip(tmp_path / "src.mp4", seconds=2.0)
    out, calls = _trim(tmp_path, src, **window)
    assert _reencoded(calls)
    assert "trim_mode" not in out["metadata"], "the re-encode response is unchanged"


@needs_ffmpeg
def test_a_source_the_reencode_would_transcode_is_not_copied(tmp_path):
    # mpeg4 is not what the tool promises to return (h264/aac), so the whole window re-encodes.
    src = _make_clip(tmp_path / "src.mp4", seconds=1.0, vcodec="mpeg4")
    out, calls = _trim(tmp_path, src, start_sec=0, end_sec=30)
    assert _reencoded(calls) and "trim_mode" not in out["metadata"]


def test_unprobeable_source_takes_the_reencode(tmp_path):
    with patch("livepeer_tool_ffmpeg.tools._probe_stream",
               return_value={"vcodec": None, "has_audio": False, "duration": 0.0}):
        assert tools._trim_covers_whole_source(0.0, 999.0, tmp_path / "x") is False


def test_failed_stream_copy_falls_back_to_the_reencode(tmp_path):
    work = tmp_path
    src = work / "inputs" / "input-0"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x" * 2048)
    calls = []

    def ffmpeg(args, *, timeout_s=300.0):
        calls.append(args)
        if "copy" in args:
            raise tools.ToolError("ffmpeg exited 1: could not copy", status=502)
        (work / "out.mp4").write_bytes(b"\x00" * 4096)

    whole = {"vcodec": "h264", "pix_fmt": "yuv420p", "has_audio": True, "acodec": "aac", "duration": 4.0}
    with patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value=whole), \
         patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[src]), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=ffmpeg):
        out = ffmpeg_trim(params={"source_url": "https://x/v.mp4", "start_sec": 0, "end_sec": 4},
                          work_dir=work, auth={})
    assert len(calls) == 2 and "libx264" in calls[1]
    assert "trim_mode" not in out["metadata"]
