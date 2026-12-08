"""ffmpeg-audio-arrange (LPA-325, LPA-326): a song section, and sounds in sequence.

ffmpeg-audio-mix can only delay a whole track, so "use the song from 0:25" and "this
sound, then that one" had no tool. These tests run the real ffmpeg on tone fixtures,
decode the output to PCM and measure which tone sounds at which second.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
from array import array
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_sdk.registry import get_registered_tools
from livepeer_tool_ffmpeg import tools as _tools  # noqa: F401 — register tools
from livepeer_tool_ffmpeg.tools import _probe_stream, ffmpeg_audio_arrange

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs the ffmpeg binary")

RATE = 48000
LOW, MID, HIGH = 440, 1000, 2000


@pytest.fixture(autouse=True)
def _ensure_ffmpeg_tools_registered():
    """tool-sdk's own suite clears the shared registry; see the note in test_tools.py."""
    if not any(t.name == "ffmpeg-concat" for t in get_registered_tools()):
        importlib.reload(_tools)
    yield


def _tones(path: Path, *parts: tuple[int, float]) -> Path:
    """A wav of (frequency, seconds) parts played one after another."""
    args = ["ffmpeg", "-v", "error", "-y"]
    for freq, seconds in parts:
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate={RATE}:duration={seconds}"]
    joined = "".join(f"[{i}:a]" for i in range(len(parts)))
    args += ["-filter_complex", f"{joined}concat=n={len(parts)}:v=0:a=1[a]", "-map", "[a]", str(path)]
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    return path


def _pcm(path: Path) -> array:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        check=True, capture_output=True, timeout=120,
    ).stdout
    samples = array("h")
    samples.frombytes(raw)
    return samples


def _pitch(samples: array, start_s: float, end_s: float) -> float:
    """The tone sounding in a window, from its zero crossings; 0 for silence."""
    window = samples[int(start_s * RATE):int(end_s * RATE)]
    if not window or max(abs(s) for s in window) < 200:
        return 0.0
    crossings = sum(1 for a, b in zip(window, window[1:]) if (a < 0) != (b < 0))
    return crossings / 2 / (end_s - start_s)


def _arrange(tmp_path: Path, sources: list[Path], segments: list[dict], **extra) -> tuple[dict, Path]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    params = {"segments": segments, **extra}
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=sources):
        out = ffmpeg_audio_arrange(params=params, work_dir=work, auth={})
    return out, work / out["output"]


def _seg(**fields) -> dict:
    return {"url": "https://x/a.mp3", "at_s": 0, **fields}


@needs_ffmpeg
def test_in_s_25_starts_at_the_sources_second_25(tmp_path):
    song = _tones(tmp_path / "song.wav", (LOW, 25.0), (HIGH, 5.0))
    out, path = _arrange(tmp_path, [song], [_seg(in_s=25)])
    pcm = _pcm(path)
    assert _pitch(pcm, 0.5, 1.5) == pytest.approx(HIGH, rel=0.02)
    assert _pitch(pcm, 3.5, 4.5) == pytest.approx(HIGH, rel=0.02)
    assert out["metadata"]["duration_sec"] == pytest.approx(5.0, abs=0.15)
    assert path.suffix == ".mp3"


@needs_ffmpeg
def test_two_segments_play_at_their_at_s(tmp_path):
    a = _tones(tmp_path / "a.wav", (LOW, 2.0))
    b = _tones(tmp_path / "b.wav", (MID, 1.5))
    out, path = _arrange(tmp_path, [a, b], [_seg(at_s=1), _seg(at_s=4)], format="wav")
    pcm = _pcm(path)
    assert _pitch(pcm, 0.1, 0.9) == 0.0
    assert _pitch(pcm, 1.2, 2.8) == pytest.approx(LOW, rel=0.02)
    assert _pitch(pcm, 3.2, 3.8) == 0.0
    assert _pitch(pcm, 4.2, 5.3) == pytest.approx(MID, rel=0.02)
    # The output ends when the last segment ends.
    assert len(pcm) / RATE == pytest.approx(5.5, abs=0.05)
    assert out["metadata"]["duration_sec"] == pytest.approx(5.5, abs=0.05)
    assert out["output"] == "out.wav"


@needs_ffmpeg
def test_out_s_ends_the_segment(tmp_path):
    song = _tones(tmp_path / "song.wav", (LOW, 2.0), (MID, 2.0), (HIGH, 2.0))
    out, path = _arrange(tmp_path, [song], [_seg(in_s=2, out_s=4)], format="wav")
    pcm = _pcm(path)
    assert _pitch(pcm, 0.3, 1.7) == pytest.approx(MID, rel=0.02)
    assert len(pcm) / RATE == pytest.approx(2.0, abs=0.05)


@needs_ffmpeg
def test_the_last_segment_to_end_sets_the_length_not_the_last_listed(tmp_path):
    long_one = _tones(tmp_path / "long.wav", (LOW, 4.0))
    short_one = _tones(tmp_path / "short.wav", (MID, 1.0))
    _, path = _arrange(tmp_path, [long_one, short_one], [_seg(), _seg(at_s=1)], format="wav")
    assert len(_pcm(path)) / RATE == pytest.approx(4.0, abs=0.05)


@needs_ffmpeg
def test_overlapping_segments_are_not_turned_down(tmp_path):
    """normalize=0: a segment keeps its level whatever else is in the mix."""
    a = _tones(tmp_path / "a.wav", (LOW, 2.0))
    b = _tones(tmp_path / "b.wav", (MID, 2.0))
    _, alone = _arrange(tmp_path, [a], [_seg()], format="wav")
    level_alone = max(abs(s) for s in _pcm(alone))
    _, both = _arrange(tmp_path, [a, b], [_seg(), _seg(at_s=1)], format="wav")
    # The first second has only segment one in it, even though two are mixed.
    level_mixed = max(abs(s) for s in _pcm(both)[:RATE // 2])
    assert level_mixed == pytest.approx(level_alone, rel=0.05)


@needs_ffmpeg
def test_mono_and_stereo_sources_arrange_together(tmp_path):
    mono = _tones(tmp_path / "mono.wav", (LOW, 1.0))
    stereo = tmp_path / "stereo.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(_tones(tmp_path / "s.wav", (MID, 1.0))),
         "-ac", "2", "-ar", "44100", str(stereo)],
        check=True, capture_output=True, timeout=120,
    )
    _, path = _arrange(tmp_path, [mono, stereo], [_seg(), _seg(at_s=1)], format="wav")
    pcm = _pcm(path)
    assert _pitch(pcm, 0.2, 0.8) == pytest.approx(LOW, rel=0.02)
    assert _pitch(pcm, 1.2, 1.8) == pytest.approx(MID, rel=0.02)
    assert _probe_stream(path)["channels"] == 2


@needs_ffmpeg
@pytest.mark.parametrize("in_s", [30, 45.5])
def test_in_s_past_the_source_end_is_a_400_naming_the_segment(tmp_path, in_s):
    good = _tones(tmp_path / "good.wav", (LOW, 30.0))
    short = _tones(tmp_path / "short.wav", (LOW, 30.0))
    with pytest.raises(ToolError, match=r"segments\[1\].*in_s") as err:
        _arrange(tmp_path, [good, short], [_seg(), _seg(at_s=2, in_s=in_s)])
    assert err.value.status == 400


@needs_ffmpeg
def test_a_source_with_no_audio_is_a_400_naming_the_segment(tmp_path):
    video = tmp_path / "v.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=8:duration=1",
         "-c:v", "libx264", "-preset", "ultrafast", str(video)],
        check=True, capture_output=True, timeout=120,
    )
    with pytest.raises(ToolError, match=r"segments\[0\].*no audio") as err:
        _arrange(tmp_path, [video], [_seg()])
    assert err.value.status == 400


@pytest.mark.parametrize("window", [{"in_s": 5, "out_s": 5}, {"in_s": 5, "out_s": 2}, {"out_s": 0}])
def test_out_s_not_greater_than_in_s_is_a_400(tmp_path, window):
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs") as fetch:
        with pytest.raises(ToolError, match=r"segments\[0\].*out_s") as err:
            ffmpeg_audio_arrange(params={"segments": [_seg(**window)]}, work_dir=tmp_path, auth={})
    assert err.value.status == 400
    fetch.assert_not_called()


@pytest.mark.parametrize("segments", [[], [_seg()] * 9, "nope", None])
def test_segment_count_is_one_to_eight(tmp_path, segments):
    with pytest.raises(ToolError, match="1-8") as err:
        ffmpeg_audio_arrange(params={"segments": segments}, work_dir=tmp_path, auth={})
    assert err.value.status == 400


@pytest.mark.parametrize(("segment", "field"), [
    ({"at_s": 0}, "url"),
    ({"url": "", "at_s": 0}, "url"),
    ({"url": "https://x/a.mp3"}, "at_s"),
    (_seg(at_s=-1), "at_s"),
    (_seg(at_s="1"), "at_s"),
    (_seg(at_s=True), "at_s"),
    (_seg(at_s=float("nan")), "at_s"),
    (_seg(in_s=-0.5), "in_s"),
    (_seg(in_s=float("inf")), "in_s"),
    (_seg(out_s="9"), "out_s"),
    ("nope", "object"),
])
def test_bad_segment_fields_are_a_400_naming_the_field(tmp_path, segment, field):
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs") as fetch:
        with pytest.raises(ToolError, match=rf"segments\[0\].*{field}") as err:
            ffmpeg_audio_arrange(params={"segments": [segment]}, work_dir=tmp_path, auth={})
    assert err.value.status == 400
    fetch.assert_not_called()


def test_unknown_format_is_a_400(tmp_path):
    with pytest.raises(ToolError, match="format") as err:
        ffmpeg_audio_arrange(params={"segments": [_seg()], "format": "flac"}, work_dir=tmp_path, auth={})
    assert err.value.status == 400


@needs_ffmpeg
def test_a_segment_placed_absurdly_late_is_a_400_before_any_render(tmp_path):
    song = _tones(tmp_path / "song.wav", (LOW, 1.0))
    with patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg") as run, pytest.raises(ToolError, match="too long") as err:
        _arrange(tmp_path, [song], [_seg(at_s=10_000_000)])
    assert err.value.status == 400
    run.assert_not_called()


def test_the_tool_declares_its_contract():
    tool = next(t for t in get_registered_tools() if t.name == "ffmpeg-audio-arrange")
    segments = tool.schema["segments"]
    assert (segments["type"], segments["min"], segments["max"], segments["required"]) == ("array", 1, 8, True)
    assert set(segments["items"]) == {"url", "in_s", "out_s", "at_s"}
    assert tool.schema["format"]["enum"] == ["mp3", "aac", "wav"]
    with pytest.raises(ToolError, match="segments"):
        tool.validate({})
