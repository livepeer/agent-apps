"""ffmpeg-concat ``cut``: the audio join (LPA-277, audible pop at clip joins).

The old cut stream-copied AAC across joins, which loses the encoder's priming
samples at every cut (a ~20ms gap then a burst), left audio ~30ms short of its
picture per clip (A/V drift), and had no fade at the edge. These tests run the
real ffmpeg on small synthetic clips whose audio is deliberately SHORTER than
the video, decode the output audio to PCM, and measure it.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_ffmpeg.tools import (
    _CONCAT_MIN_FREE_BYTES, _clip_video_seconds, _copy_eligible, _cut_audio, _cut_audio_filter, _probe_stream, ffmpeg_concat,
)

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs the ffmpeg binary")

RATE = 48000
AAC_FRAME_S = 1024 / RATE  # ~21ms


def _make_clip(path: Path, seconds: float = 2.0, audio_seconds: float | None = 1.97,
               freq: int | None = 440) -> Path:
    """h264 + AAC clip. Audio is shorter than the picture by default, like the
    real sources. ``freq=None`` makes an audio-less clip."""
    args = ["ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}"]
    if freq is not None:
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={audio_seconds}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if freq is not None:
        args += ["-c:a", "aac", "-b:a", "128k"]
    args.append(str(path))
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    return path


def _make_vfr_clip(path: Path) -> Path:
    """30fps clip with 7 of every 10 frames dropped but timestamps kept: 27
    frames over 2.77s. r_frame_rate says 30/1, so frames/fps (0.9s) is wrong."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
         "-vf", "select='lt(mod(n,10),3)'", "-fps_mode", "passthrough",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True, capture_output=True, timeout=120)
    return path


def _make_late_clip(path: Path, tone: int = 440) -> Path:
    """24fps picture that starts 0.5s in (2.0s of it); 2.5s of audio from 0.

    Keep the offset instead of letting older ffmpeg duplicate frames back to 0.
    """
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-itsoffset", "0.5",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=2",
         "-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000:duration=2.5",
         "-fps_mode", "passthrough",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True, capture_output=True, timeout=120)
    return path


def _probe(path: Path) -> dict:
    data = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        check=True, capture_output=True, text=True, timeout=60).stdout)
    v = next(s for s in data["streams"] if s["codec_type"] == "video")
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    return {"v": v, "a": a}


def _packets(path: Path, kind: str) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", f"{kind}:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True, timeout=60).stdout
    return int(out.strip().rstrip(","))


def _pcm(path: Path) -> list[float]:
    """The output's audio decoded to mono float samples at 48k."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(RATE),
         "-f", "f32le", "-"], check=True, capture_output=True, timeout=60).stdout
    samples = array("f")
    samples.frombytes(raw)
    return list(samples)


def _rms_db(samples: list[float]) -> float:
    if not samples:
        return -200.0
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    return 20 * math.log10(rms) if rms > 0 else -200.0


def _windows_db(samples: list[float], lo_s: float, hi_s: float, win_s: float = 0.005) -> list[float]:
    w = int(win_s * RATE)
    a, b = int(lo_s * RATE), int(hi_s * RATE)
    return [_rms_db(samples[i:i + w]) for i in range(a, b - w, w)]


def _run(tmp_path: Path, clips: list[Path], **extra) -> tuple[dict, Path]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=clips):
        result = ffmpeg_concat(
            params={"clips": [f"https://x/c{i}.mp4" for i in range(len(clips))],
                    "transition": "cut", **extra},
            work_dir=work, auth={})
    return result, work / result["output"]


@needs_ffmpeg
def test_audio_and_video_durations_match_and_start_at_zero(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4") for i in range(3)]
    _, out = _run(tmp_path, clips)
    p = _probe(out)
    v_dur, a_dur = float(p["v"]["duration"]), float(p["a"]["duration"])
    assert v_dur == pytest.approx(6.0, abs=0.05)
    assert abs(a_dur - v_dur) <= AAC_FRAME_S + 1e-3
    assert float(p["v"]["start_time"]) == pytest.approx(0.0, abs=0.01)
    assert float(p["a"]["start_time"]) == pytest.approx(0.0, abs=0.025)


@needs_ffmpeg
def test_real_audio_tail_fades_smoothly_before_the_join(tmp_path):
    # Sources whose audio is ~30ms short of the picture: the edge fade must sit
    # at the end of the REAL audio (before the pad), not inside the silence.
    clips = [_make_clip(tmp_path / f"c{i}.mp4") for i in range(2)]
    _, out = _run(tmp_path, clips)
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    # Locate the end of real audio of clip 0 (~1.97s) as the last non-silent sample.
    lo, hi = int(1.9 * RATE), int(2.0 * RATE)
    end = max(i for i in range(lo, hi) if abs(pcm[i]) > 1e-4)
    # No hard step: the last 5ms of real audio is far below steady state...
    assert _rms_db(pcm[end - int(0.005 * RATE):end + 1]) < steady - 12
    # ...and the sample at the cut is already near zero.
    assert abs(pcm[end]) < 0.02 * max(abs(x) for x in pcm[end - 480:end - 240])
    # The audio before the fade is untouched.
    assert _rms_db(pcm[end - int(0.05 * RATE):end - int(0.02 * RATE)]) > steady - 3


@needs_ffmpeg
def test_source_fade_in_softens_the_start_of_every_clip(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4") for i in range(2)]
    _, out = _run(tmp_path, clips, audio_source_fade_in_ms=150)
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    assert _rms_db(pcm[:int(0.010 * RATE)]) < steady - 20
    # And the second clip's start (the join at 2.0s) too.
    assert _rms_db(pcm[int(2.0 * RATE):int(2.010 * RATE)]) < steady - 20
    # Fade is over by 200ms.
    assert _rms_db(pcm[int(0.2 * RATE):int(0.3 * RATE)]) > steady - 3


@needs_ffmpeg
def test_default_has_no_source_fade_in(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4") for i in range(2)]
    _, out = _run(tmp_path, clips)
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    assert _rms_db(pcm[int(0.02 * RATE):int(0.06 * RATE)]) > steady - 3


@needs_ffmpeg
def test_an_input_without_audio_becomes_a_silent_segment(tmp_path):
    clips = [_make_clip(tmp_path / "c0.mp4"),
             _make_clip(tmp_path / "c1.mp4", freq=None),
             _make_clip(tmp_path / "c2.mp4")]
    _, out = _run(tmp_path, clips)
    p = _probe(out)
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    assert _rms_db(pcm[int(2.1 * RATE):int(3.9 * RATE)]) < steady - 60  # the silent clip
    assert _rms_db(pcm[int(4.2 * RATE):int(5.8 * RATE)]) > steady - 3   # audio resumes


@needs_ffmpeg
def test_all_silent_inputs_stay_video_only(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4", freq=None) for i in range(2)]
    _, out = _run(tmp_path, clips)
    p = _probe(out)
    assert p["a"] is None
    assert float(p["v"]["duration"]) == pytest.approx(4.0, abs=0.05)


@needs_ffmpeg
def test_video_is_still_stream_copied_on_the_fast_path(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4") for i in range(2)]
    _, out = _run(tmp_path, clips)
    p = _probe(out)
    assert p["v"]["codec_name"] == "h264"
    assert p["a"]["codec_name"] == "aac" and int(p["a"]["sample_rate"]) == RATE
    assert p["a"]["channels"] == 2
    # Copy keeps every packet: 48 frames in = 48 video packets out, and the
    # picture is identical to the source (same SPS/PPS, no re-encode).
    assert _packets(out, "v") == sum(_packets(c, "v") for c in clips) == 96


@needs_ffmpeg
def test_audio_longer_than_video_does_not_push_later_video_late(tmp_path):
    clips = [_make_clip(tmp_path / f"c{i}.mp4", audio_seconds=2.4) for i in range(3)]
    _, out = _run(tmp_path, clips)
    p = _probe(out)
    assert float(p["v"]["duration"]) == pytest.approx(6.0, abs=0.05)
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3


@needs_ffmpeg
@pytest.mark.parametrize("room_for_stitch", [True, False])
def test_mixed_formats_take_the_reencode_fallback_with_matching_audio(tmp_path, room_for_stitch):
    work = tmp_path / "work"
    inputs_dir = work / "inputs"
    inputs_dir.mkdir(parents=True)
    (work / "cut_video.mp4").touch()  # a stale intermediate from a rejected copy
    c0 = _make_clip(inputs_dir / "c0.mp4")
    c1 = inputs_dir / "c1.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1.97",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(c1)],
        check=True, capture_output=True, timeout=120)
    def disk_usage(path):
        normalized_bytes = sum(p.stat().st_size for p in (path / "norm").glob("*.mp4"))
        if normalized_bytes:
            assert not (work / "cut_video.mp4").exists()
        if normalized_bytes and not room_for_stitch:
            return SimpleNamespace(free=_CONCAT_MIN_FREE_BYTES + normalized_bytes - 1)
        return SimpleNamespace(free=1 << 40)

    def cut_audio(*args):
        assert not (work / "norm").exists()
        return _cut_audio(*args)

    with patch("livepeer_tool_ffmpeg.tools.sdk.shutil.disk_usage", side_effect=disk_usage), \
         patch("livepeer_tool_ffmpeg.tools._cut_audio", side_effect=cut_audio):
        if not room_for_stitch:
            with pytest.raises(ToolError, match="insufficient disk space") as exc:
                _run(tmp_path, [c0, c1])
            assert exc.value.status == 507
            assert not (work / "cut_video.mp4").exists()
            assert not (work / "norm").exists()
            assert not inputs_dir.exists()
            return
        _, out = _run(tmp_path, [c0, c1])
    assert not (out.parent / "norm").exists()
    p = _probe(out)
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3
    assert float(p["v"]["duration"]) == pytest.approx(4.0, abs=0.1)


@needs_ffmpeg
@pytest.mark.parametrize("room_for_stitch", [True, False])
def test_reencode_fallback_uses_scaled_reserve_on_512mib_scratch(tmp_path, room_for_stitch):
    scratch_total = 512 * 1024**2
    scaled_reserve = scratch_total // 8
    work = tmp_path / "work"
    inputs_dir = work / "inputs"
    inputs_dir.mkdir(parents=True)
    c0 = _make_clip(inputs_dir / "c0.mp4")
    c1 = inputs_dir / "c1.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1.97",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(c1)],
        check=True, capture_output=True, timeout=120)

    seen_norm = False

    def disk_usage(path):
        nonlocal seen_norm
        normalized_bytes = sum(p.stat().st_size for p in (path / "norm").glob("*.mp4")) if (path / "norm").exists() else 0
        if normalized_bytes:
            seen_norm = True
            free = scaled_reserve + normalized_bytes if room_for_stitch else scaled_reserve + normalized_bytes - 1
            return SimpleNamespace(total=scratch_total, free=free)
        return SimpleNamespace(total=scratch_total, free=scratch_total)

    with patch("livepeer_tool_ffmpeg.tools.sdk.shutil.disk_usage", side_effect=disk_usage):
        if not room_for_stitch:
            with pytest.raises(ToolError, match="insufficient disk space") as exc:
                _run(tmp_path, [c0, c1])
            assert seen_norm
            assert exc.value.status == 507
            assert not (work / "norm").exists()
            assert not inputs_dir.exists()
            return
        _, out = _run(tmp_path, [c0, c1])
    assert seen_norm
    assert not (out.parent / "norm").exists()
    p = _probe(out)
    assert float(p["v"]["duration"]) == pytest.approx(4.0, abs=0.1)


@needs_ffmpeg
def test_single_clip_cut_keeps_video_and_fades_only_the_start(tmp_path):
    clip = _make_clip(tmp_path / "c0.mp4")
    _, out = _run(tmp_path, [clip], audio_source_fade_in_ms=150)
    p = _probe(out)
    assert p["v"]["codec_name"] == "h264"
    assert _packets(out, "v") == _packets(clip, "v") == 48
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    assert _rms_db(pcm[:int(0.010 * RATE)]) < steady - 20
    assert _rms_db(pcm[int(0.2 * RATE):int(0.3 * RATE)]) > steady - 3


@pytest.mark.parametrize("transition", ["crossfade-300", "fade-black"])
def test_single_clip_transition_is_a_400(tmp_path, transition):
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[]) as fetch:
        with pytest.raises(ToolError) as e:
            ffmpeg_concat(params={"clips": ["https://x/a.mp4"], "transition": transition},
                          work_dir=tmp_path, auth={})
    assert e.value.status == 400
    fetch.assert_not_called()


@needs_ffmpeg
def test_variable_frame_rate_is_measured_by_stream_duration_and_not_copied(tmp_path):
    vfr = _make_vfr_clip(tmp_path / "vfr.mp4")
    prof = _probe_stream(vfr)
    assert _clip_video_seconds(prof) == pytest.approx(2.767, abs=0.01)  # not 27/30 = 0.9
    other = _make_clip(tmp_path / "c.mp4", seconds=2.0, audio_seconds=2.0)
    assert not _copy_eligible([prof, _probe_stream(other)])
    _, out = _run(tmp_path, [vfr, other])
    p = _probe(out)
    # 2.767s + 2.0s, to within the 24fps re-time; the audio follows the video.
    assert float(p["v"]["duration"]) == pytest.approx(4.75, abs=0.1)
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    # The vfr clip's whole 2.77s keeps its audio (the old 0.9s cut left silence).
    assert _rms_db(pcm[int(2.0 * RATE):int(2.6 * RATE)]) > steady - 3


@needs_ffmpeg
def test_late_starting_picture_is_renormalized_and_audio_lines_up_with_it(tmp_path):
    late = _make_late_clip(tmp_path / "late.mp4")
    prof = _probe_stream(late)
    assert prof["video_start"] == pytest.approx(0.5, abs=0.01) and prof["audio_start"] == 0.0
    assert _packets(late, "v") == 48  # exactly 2s at 24fps; no leading duplicates
    assert not _copy_eligible([prof])
    # Second clip's tone differs, so where the first clip's audio ends is visible.
    _, out = _run(tmp_path, [late, _make_late_clip(tmp_path / "late2.mp4", tone=880)])
    p = _probe(out)
    assert float(p["v"]["start_time"]) == pytest.approx(0.0, abs=0.01)
    assert float(p["v"]["duration"]) == pytest.approx(4.0, abs=0.1)
    assert abs(float(p["a"]["duration"]) - float(p["v"]["duration"])) <= AAC_FRAME_S + 1e-3
    # Audio began 0.5s before the picture; the first 0.5s of audio is dropped so
    # sound and picture start together: the output opens with audio, not with
    # 0.5s of audio that belonged to nothing.
    pcm = _pcm(out)
    steady = _rms_db(pcm[int(0.5 * RATE):int(1.5 * RATE)])
    assert _rms_db(pcm[int(0.05 * RATE):int(0.15 * RATE)]) > steady - 3


def test_copy_eligibility_ignores_audio_params():
    v = {"vcodec": "h264", "width": 640, "height": 360, "pix_fmt": "yuv420p", "fps": "24/1"}
    assert _copy_eligible([{**v, "has_audio": True, "acodec": "aac", "sample_rate": "44100"},
                           {**v, "has_audio": False}])


@needs_ffmpeg
def test_all_silent_inputs_on_the_fallback_get_a_silent_audio_track(tmp_path):
    a = _make_clip(tmp_path / "a.mp4", freq=None)
    b = tmp_path / "b.mp4"
    subprocess.run(  # different size: not copy-eligible, so the re-encode fallback runs
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(b)],
        check=True, capture_output=True, timeout=120)
    _, out = _run(tmp_path, [a, b])
    p = _probe(out)
    assert p["a"] is not None
    assert _rms_db(_pcm(out)) < -90


class TestFilterGraph:
    def test_segment_ends_come_from_cumulative_sample_boundaries(self):
        # 3 x 1/3 s: each segment is 16000 samples, and the total is exactly 48000
        # rather than 3 x round(0.333333*48000) accumulating an error.
        g = _cut_audio_filter([1 / 3, 1 / 3, 1 / 3], 0.008, 0.0)
        import re
        ends = [int(x) for x in re.findall(r"atrim=end_sample=(\d+)", g)]
        assert sum(ends) == 48000
        d = [6.12, 6.12]
        ends = [int(x) for x in re.findall(r"atrim=end_sample=(\d+)", _cut_audio_filter(d, 0.008, 0.0))]
        assert sum(ends) == round(12.24 * RATE)

    def test_fades_edge_internal_only_and_source_fade_wins_when_larger(self):
        g = _cut_audio_filter([2.0, 2.0], 0.008, 0.150)
        segs = g.split(";")
        assert "afade=t=in:d=0.150000:curve=hsin" in segs[0]
        assert "afade=t=out:st=1.992000:d=0.008000:curve=hsin" in segs[0]
        assert segs[0].index("atrim") < segs[0].index("afade=t=out")  # audio fills the segment
        assert "afade=t=in:d=0.150000:curve=hsin" in segs[1]
        assert "afade=t=out" not in segs[1]
        assert segs[2] == "[s0][s1]concat=n=2:v=0:a=1[a]"

    def test_short_audio_fades_out_before_apad(self):
        seg = _cut_audio_filter([2.0, 2.0], 0.008, 0.0, [1.97, 2.0]).split(";")[0]
        assert seg.index("afade=t=out:st=1.962000") < seg.index("apad") < seg.index("atrim")
        assert seg.count("afade=t=out") == 1

    def test_audio_is_aligned_to_the_first_frame(self):
        head = _cut_audio_filter([2.0], 0.0, 0.0, [2.5], [0.5])
        assert "atrim=start=0.500000,asetpts=PTS-STARTPTS" in head
        assert "adelay" in _cut_audio_filter([2.0], 0.0, 0.0, [2.0], [-0.25])
        assert "adelay=250:all=1" in _cut_audio_filter([2.0], 0.0, 0.0, [2.0], [-0.25])
        assert "atrim=start" not in _cut_audio_filter([2.0], 0.0, 0.0, [2.0], [0.0])

    def test_zero_fades_emit_no_afade(self):
        assert "afade" not in _cut_audio_filter([2.0, 2.0], 0.0, 0.0)


@pytest.mark.parametrize("key", ["audio_edge_fade_ms", "audio_source_fade_in_ms"])
@pytest.mark.parametrize("bad", [-1, 501, 1.5, "8", True])
def test_fade_params_are_validated(tmp_path, key, bad):
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[]):
        with pytest.raises(ToolError) as e:
            ffmpeg_concat(params={"clips": ["https://x/a.mp4"] * 2, key: bad},
                          work_dir=tmp_path, auth={})
    assert e.value.status == 400
