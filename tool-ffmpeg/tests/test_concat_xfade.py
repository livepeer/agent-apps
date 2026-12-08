"""ffmpeg-concat transitions across N clips (Candy PR 9, rung C7b).

Two layers:

* The offset arithmetic, as a pure function. xfade's ``offset`` is measured on
  the ACCUMULATED output, so every join after the first depends on every clip
  before it. The old 2-clip graph hard-coded ``offset=4.7`` — right only for a
  5-second first clip — which is the kind of error a hand-written expectation
  catches and a mocked ffmpeg never would.
* The real thing: ffmpeg renders 2, 3 and 6 generated clips of MIXED aspect and
  mixed audio, and ffprobe must measure ``sum(durations) - (N-1) * 0.3``. This
  is the rung's own assertion, run on the binary rather than on the argv.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_ffmpeg.tools import _xfade_filter, _xfade_target, ffmpeg_concat

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs the ffmpeg binary")


def _offsets(graph: str) -> list[float]:
    return [float(m) for m in re.findall(r"xfade=transition=\w+:duration=0\.291667:offset=([0-9.]+)", graph)]


class TestOffsets:
    def test_two_clips_join_point_tracks_the_first_clip(self):
        # The overlap is 7 frames at 24fps (7/24 s), so every offset sits on a frame.
        assert _offsets(_xfade_filter([5.0, 5.0], "crossfade-300")) == [4.708333]
        # The case the hard-coded 4.7 got wrong.
        assert _offsets(_xfade_filter([3.0, 5.0], "crossfade-300")) == [2.708333]

    def test_offsets_accumulate_over_the_stitched_output(self):
        # running length after each join: 4 → 4+6-7/24=9.7083 → 9.7083+3-7/24=12.4167
        assert _offsets(_xfade_filter([4.0, 6.0, 3.0, 2.0], "crossfade-300")) == [3.708333, 9.416667, 12.125]

    def test_six_clips_have_five_joins_and_one_output_pair(self):
        g = _xfade_filter([2.0] * 6, "fade-black")
        assert len(_offsets(g)) == 5
        assert g.count("acrossfade=d=0.291667") == 5
        assert g.count("[v]") == 1 and g.count("[a]") == 1
        assert "transition=fadeblack" in g and "transition=fade:" not in g

    def test_crossfade_uses_the_fade_transition(self):
        assert "xfade=transition=fade:" in _xfade_filter([2.0, 2.0], "crossfade-300")

    def test_both_streams_are_cut_to_the_video_length_and_retimed(self):
        # xfade and acrossfade are independent chains; a clip whose audio runs
        # long or short would otherwise slide every later join out of sync.
        # Audio comes from the SOURCE inputs (3..5 here) through the cut path's segment builder: re-zeroed first,
        # then padded and cut to exactly the clip's video length in samples (LPA-762).
        g = _xfade_filter([2.0, 3.5, 2.0], "crossfade-300")
        assert "[1:v]trim=end=3.500,setpts=PTS-STARTPTS,fps=24[v1]" in g
        assert "[4:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,apad,atrim=end_sample=168000,asetpts=PTS-STARTPTS[s4]" in g
        assert "[1:a]" not in g

    def test_a_late_audio_or_late_picture_is_aligned_before_the_join(self):
        # offset = video start - audio start. Positive: the audio began before the picture, so that lead is dropped.
        g = _xfade_filter([2.0, 2.0], "crossfade-300", offsets=[0.15, -0.15], audio_durations=[2.0, 2.0])
        assert "[2:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,atrim=start=0.150000,asetpts=PTS-STARTPTS" in g
        # Negative: the audio began after the picture, so it is delayed by that much.
        assert "[3:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,adelay=150:all=1" in g


    def test_source_fade_in_is_applied_to_each_input_before_acrossfade(self):
        g = _xfade_filter([2.0, 2.0], "crossfade-300", source_fade_in_ms=150)
        assert g.count("afade=t=in:d=0.150000:curve=hsin") == 2
        assert "afade" not in _xfade_filter([2.0, 2.0], "crossfade-300")


class TestTarget:
    def test_the_largest_frame_is_kept_when_small(self):
        assert _xfade_target([{"width": 640, "height": 360}, {"width": 360, "height": 640}]) == (640, 640)

    def test_a_4k_input_is_capped_to_the_long_edge_budget(self):
        w, h = _xfade_target([{"width": 3840, "height": 2160}, {"width": 1280, "height": 720}])
        assert max(w, h) <= 1920 and w % 2 == 0 and h % 2 == 0
        assert (w, h) == (1920, 1080)


# ── real ffmpeg ──────────────────────────────────────────────────────────

ASPECTS = [(640, 360), (360, 640), (480, 480)]


def _make_clip(path: Path, w: int, h: int, seconds: float, with_audio: bool, audio_seconds: float | None = None) -> Path:
    """A generated clip. ``audio_seconds`` lets the audio run longer or shorter
    than the picture — the case a container-duration offset gets wrong."""
    a_len = seconds if audio_seconds is None else audio_seconds
    args = ["ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=30:duration={seconds}"]
    if with_audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={a_len}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        args += ["-c:a", "aac"]
    args.append(str(path))
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    return path


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout
    data = json.loads(out)
    v = next(s for s in data["streams"] if s["codec_type"] == "video")
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    return {
        # The CONTAINER duration is the longest stream, so a broken video
        # timeline hides behind a correct audio one. Measure each stream.
        "duration": float(data["format"]["duration"]),
        "video_duration": float(v["duration"]),
        "audio_duration": float(a["duration"]) if a else None,
        "width": v["width"],
        "height": v["height"],
        "has_audio": any(s["codec_type"] == "audio" for s in data["streams"]),
    }


def _render(tmp_path: Path, specs: list[tuple], transition: str) -> tuple[dict, dict]:
    src = tmp_path / "src"
    src.mkdir()
    clips = [_make_clip(src / f"c{i}.mp4", *spec) for i, spec in enumerate(specs)]
    work = tmp_path / "work"
    work.mkdir()
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=clips):
        result = ffmpeg_concat(
            params={"clips": [f"https://x/c{i}.mp4" for i in range(len(clips))], "transition": transition},
            work_dir=work,
            auth={},
        )
    return result, _probe(work / result["output"])


@needs_ffmpeg
@pytest.mark.parametrize(
    "n,transition",
    [(2, "crossfade-300"), (3, "crossfade-300"), (6, "crossfade-300"), (6, "fade-black"), (12, "crossfade-300")],
)
def test_n_clip_transition_duration_is_sum_minus_overlaps(tmp_path, n, transition):
    # Mixed aspect, mixed lengths, and one clip with no audio track at all.
    specs = [
        (*ASPECTS[i % len(ASPECTS)], 1.5 + 0.5 * (i % 3), i != 1)
        for i in range(n)
    ]
    result, probed = _render(tmp_path, specs, transition)

    expected = sum(spec[2] for spec in specs) - (n - 1) * 0.3
    assert abs(probed["video_duration"] - expected) <= 0.1, (probed, expected)
    assert abs(probed["audio_duration"] - expected) <= 0.1, (probed, expected)
    assert abs(probed["duration"] - expected) <= 0.1, (probed, expected)
    # Letterboxed onto the largest frame of the set, and audio survives.
    assert (probed["width"], probed["height"]) == (640, 640)
    assert probed["has_audio"]
    assert result["metadata"]["clip_count"] == n
    assert result["metadata"]["transition"] == transition


@needs_ffmpeg
@pytest.mark.parametrize("audio_delta", [+0.5, -1.0], ids=["audio-longer", "audio-shorter"])
def test_a_clip_whose_audio_is_not_its_picture_length_stays_in_sync(tmp_path, audio_delta):
    # The middle clip's audio runs past (or stops before) its picture. The old
    # graph offset every later join by the CONTAINER length and dropped or
    # desynced the clips after it; both streams must still come out right.
    specs = [(640, 360, 2.0, True), (640, 360, 2.0, True, 2.0 + audio_delta), (640, 360, 2.0, True), (640, 360, 2.0, True)]
    _, probed = _render(tmp_path, specs, "crossfade-300")
    expected = 8.0 - 3 * 0.3
    assert abs(probed["video_duration"] - expected) <= 0.1, (probed, expected)
    assert abs(probed["audio_duration"] - expected) <= 0.1, (probed, expected)


@needs_ffmpeg
def test_a_short_clip_with_no_audio_cannot_slip_past_the_guard(tmp_path):
    # A silent clip is padded with a synthesized track whose length can
    # overshoot the picture; the guard must measure the picture.
    with pytest.raises(ToolError) as exc:
        _render(tmp_path, [(640, 360, 2.0, True), (640, 360, 0.45, False), (640, 360, 2.0, True)], "crossfade-300")
    assert exc.value.status == 400
    assert "at least 0.7s" in exc.value.message


@needs_ffmpeg
def test_a_4k_clip_is_stitched_at_the_capped_frame(tmp_path):
    _, probed = _render(tmp_path, [(3840, 2160, 1.0, True), (640, 360, 1.0, True)], "crossfade-300")
    assert max(probed["width"], probed["height"]) <= 1920


def test_more_clips_than_the_budget_is_refused_before_anything_is_fetched(tmp_path):
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs") as fetch:
        with pytest.raises(ToolError) as exc:
            ffmpeg_concat(
                params={"clips": [f"https://x/c{i}.mp4" for i in range(13)], "transition": "crossfade-300"},
                work_dir=tmp_path,
                auth={},
            )
    assert exc.value.status == 400 and "up to 12 clips" in exc.value.message
    fetch.assert_not_called()


def test_too_much_footage_is_refused_before_anything_is_encoded(tmp_path):
    clips = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
    for clip in clips:
        clip.touch()
    long = {"width": 640, "height": 360, "has_audio": True, "duration": 100.0, "video_duration": 100.0}
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=clips), \
         patch("livepeer_tool_ffmpeg.tools.sdk.require_free_space"), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value=long), \
         patch("livepeer_tool_ffmpeg.tools._normalize_clip") as normalize:
        with pytest.raises(ToolError) as exc:
            ffmpeg_concat(params={"clips": ["https://x/a.mp4", "https://x/b.mp4"], "transition": "fade-black"}, work_dir=tmp_path, auth={})
    assert exc.value.status == 400 and "90s" in exc.value.message
    normalize.assert_not_called()


def _raw_h264(dirpath: Path, n: int, seconds: float = 4.0) -> list[Path]:
    """Raw H.264 elementary streams: they probe with NO duration, so any budget
    read from metadata alone counts them as 0s."""
    dirpath.mkdir(exist_ok=True)
    out = []
    for i in range(n):
        p = dirpath / f"r{i}.h264"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=24:duration={seconds}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-f", "h264", str(p)], check=True, capture_output=True, timeout=120)
        out.append(p)
    return out


@needs_ffmpeg
def test_footage_with_no_duration_metadata_is_still_bounded_by_the_budget(tmp_path):
    # Budget patched down to 5s so the test renders seconds, not minutes.
    raw = _raw_h264(tmp_path / "src", 2)
    work = tmp_path / "work"
    work.mkdir()
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=raw), \
         patch("livepeer_tool_ffmpeg.tools._XFADE_MAX_TOTAL_S", 5.0):
        result = ffmpeg_concat(params={"clips": ["https://x/a", "https://x/b"], "transition": "crossfade-300"}, work_dir=work, auth={})
    probed = _probe(work / result["output"])
    # The second clip's encode stops at the budget left, so the output can
    # never hold the ~8s the raw files carry.
    assert probed["video_duration"] <= 5.0 - 0.3 + 0.1, probed


@needs_ffmpeg
def test_once_the_budget_is_spent_the_next_clip_is_a_clean_400(tmp_path):
    raw = _raw_h264(tmp_path / "src", 3)
    work = tmp_path / "work"
    work.mkdir()
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=raw), \
         patch("livepeer_tool_ffmpeg.tools._XFADE_MAX_TOTAL_S", 5.0):
        with pytest.raises(ToolError) as exc:
            ffmpeg_concat(params={"clips": ["https://x/a", "https://x/b", "https://x/c"], "transition": "crossfade-300"}, work_dir=work, auth={})
    assert exc.value.status == 400 and "already fill it" in exc.value.message


@needs_ffmpeg
def test_a_clip_too_short_to_transition_is_a_clean_400(tmp_path):
    with pytest.raises(ToolError) as exc:
        _render(tmp_path, [(640, 360, 2.0, True), (640, 360, 0.4, True), (640, 360, 2.0, True)], "crossfade-300")
    assert exc.value.status == 400
    assert "at least 0.7s" in exc.value.message


@needs_ffmpeg
def test_cut_is_unchanged_by_the_transition_path(tmp_path):
    specs = [(640, 360, 2.0, True), (640, 360, 1.5, True), (640, 360, 2.5, True)]
    _, probed = _render(tmp_path, specs, "cut")
    assert abs(probed["video_duration"] - 6.0) <= 0.15
    assert abs(probed["duration"] - 6.0) <= 0.15
