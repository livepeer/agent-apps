"""A/V sync, measured on real renders (LPA-762, LPA-541).

Every clip carries a white flash and a 1 kHz beep at the same instant. After a
stitch, the flash and the beep of each clip must still be as far apart as they
were in the source: the join may add no offset. The old transition path let the
sound sit up to ~17ms off its picture (a 7.2-frame overlap) and lost up to
335ms over three clips whose audio started late.

The mux tests check that mixing a music bed keeps the film's own sound.
"""

from __future__ import annotations

import shutil
import subprocess
from array import array
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_ffmpeg.tools import _concat_cut, _concat_xfade, ffmpeg_mux

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs the ffmpeg binary")

RATE = 48000
MARK = 1.0  # flash + beep at this second of every clip
HALF_FRAME_MS = 21  # 24 fps


def _run(args: list[str]) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True, timeout=180)


def _marker_clip(path: Path, *, secs: float = 3.0, fps: int = 24, audio_secs: float | None = None,
                 video_late: float = 0.0, audio_late: float = 0.0, bframes: bool = False) -> Path:
    video = (f"color=black:size=320x180:rate={fps}:duration={secs},"
             f"drawbox=c=white:t=fill:enable='between(t,{MARK},{MARK}+0.25)'")
    audio = f"aevalsrc='if(between(t,{MARK},{MARK}+0.25),0.8*sin(2*PI*1000*t),0)':s={RATE}:d={audio_secs or secs}"
    args: list[str] = []
    if video_late:
        args += ["-itsoffset", str(video_late)]
    args += ["-f", "lavfi", "-i", video]
    if audio_late:
        args += ["-itsoffset", str(audio_late)]
    args += ["-f", "lavfi", "-i", audio, "-c:v", "libx264", "-preset", "medium" if bframes else "ultrafast",
             "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)]
    _run(args)
    return path


def _flashes(path: Path) -> list[float]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-f", "lavfi", "-i", f"movie={path},signalstats",
         "-show_entries", "frame=pts_time:frame_tags=lavfi.signalstats.YAVG", "-of", "csv=p=0"],
        capture_output=True, text=True, timeout=180).stdout
    times, lit = [], False
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or not parts[1]:
            continue
        on = float(parts[1]) > 120
        if on and not lit:
            times.append(float(parts[0]))
        lit = on
    return times


def _pcm(path: Path) -> array:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE),
                          "-af", "aresample=async=0:first_pts=0", "-f", "s16le", "-"],
                         capture_output=True, timeout=180).stdout
    pcm = array("h")
    pcm.frombytes(raw[: len(raw) // 2 * 2])
    return pcm


def _beeps(path: Path) -> list[float]:
    times, quiet = [], RATE
    for i, s in enumerate(_pcm(path)):
        if abs(s) > 6000:
            if quiet > RATE // 10:
                times.append(i / RATE)
            quiet = 0
        else:
            quiet += 1
    return times


def _offsets_ms(path: Path) -> list[int]:
    """beep - flash for each marker, in ms."""
    return [round((b - f) * 1000) for f, b in zip(_flashes(path), _beeps(path))]


def _added(clips: list[Path], work: Path, transition: str) -> list[int]:
    work.mkdir(parents=True, exist_ok=True)
    out = work / "out.mp4"
    if transition == "cut":
        _concat_cut(list(clips), out, work, 8, 30)
    else:
        _concat_xfade(list(clips), out, work, transition, 30)
    source = [_offsets_ms(c)[0] for c in clips]
    stitched = _offsets_ms(out)
    assert len(stitched) == len(clips), f"expected {len(clips)} markers in the stitch, found {len(stitched)}"
    return [g - s for g, s in zip(stitched, source)]


LAYOUTS = {
    "plain x4": lambda d: [_marker_clip(d / f"p{i}.mp4") for i in range(4)],
    "b-frames x4": lambda d: [_marker_clip(d / f"b{i}.mp4", bframes=True) for i in range(4)],
    "audio short x4": lambda d: [_marker_clip(d / f"s{i}.mp4", audio_secs=2.9) for i in range(4)],
    "audio long x4": lambda d: [_marker_clip(d / f"l{i}.mp4", audio_secs=3.3) for i in range(4)],
    "audio starts late x3": lambda d: [_marker_clip(d / f"a{i}.mp4", audio_late=0.15) for i in range(3)],
    "picture starts late x3": lambda d: [_marker_clip(d / f"v{i}.mp4", video_late=0.15) for i in range(3)],
    "mixed 24/30 fps": lambda d: [_marker_clip(d / "m0.mp4"), _marker_clip(d / "m1.mp4", fps=30), _marker_clip(d / "m2.mp4")],
    "six odd lengths": lambda d: [_marker_clip(d / f"o{i}.mp4", secs=5.04 + 0.01 * i, audio_secs=5.0, bframes=True) for i in range(6)],
}


@pytest.mark.parametrize("transition", ["cut", "crossfade-300", "fade-black"])
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_join_adds_no_offset_between_picture_and_sound(tmp_path, transition, layout):
    clips = LAYOUTS[layout](tmp_path)
    added = _added(clips, tmp_path / "work", transition)
    assert max(abs(a) for a in added) <= HALF_FRAME_MS, f"{transition} / {layout}: added {added} ms"


def test_twelve_transitions_do_not_accumulate(tmp_path):
    # 11 joins, the most one transition stitch takes.
    clips = [_marker_clip(tmp_path / f"c{i}.mp4") for i in range(12)]
    added = _added(clips, tmp_path / "work", "crossfade-300")
    assert max(abs(a) for a in added) <= HALF_FRAME_MS, f"added {added} ms"


# ── ffmpeg-mux: a music bed under the film's own sound (LPA-541) ──

def _tone(path: Path, freq: int, secs: float, volume: float = 0.8) -> Path:
    _run(["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate={RATE}:duration={secs}", "-af", f"volume={volume}",
          "-c:a", "libmp3lame", str(path)])
    return path


def _band(path: Path, freq: int) -> float:
    """RMS of the output audio in a narrow band around ``freq`` (0..1)."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE),
                          "-af", f"bandpass=f={freq}:width_type=h:w=60", "-f", "s16le", "-"],
                         capture_output=True, timeout=180).stdout
    pcm = array("h")
    pcm.frombytes(raw[: len(raw) // 2 * 2])
    body = pcm[RATE // 2: len(pcm) - RATE // 2] or pcm
    return (sum(s * s for s in body) / max(1, len(body))) ** 0.5 / 32768


def _mux(tmp_path: Path, video: Path, music: Path, **params) -> tuple[dict, Path]:
    work = tmp_path / "mux"
    work.mkdir()
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[video, music]):
        out = ffmpeg_mux(params={"video_url": "https://x/v.mp4", "audio_url": "https://x/m.mp3", **params},
                         work_dir=work, auth={})
    return out, work / "out.mp4"


def _mux_plain(tmp_path: Path, video: Path, music: Path) -> Path:
    work = tmp_path / "mux_plain"
    work.mkdir()
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[video, music]):
        ffmpeg_mux(params={"video_url": "https://x/v.mp4", "audio_url": "https://x/m.mp3", "audio_fill": "loop"}, work_dir=work, auth={})
    return work / "out.mp4"


def _speaking_clip(path: Path) -> Path:
    """A clip whose own sound is a steady 440 Hz tone at 0.5 (stands in for a voice)."""
    _run(["-f", "lavfi", "-i", "color=black:size=320x180:rate=24:duration=4",
          "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration=4", "-af", "volume=0.5",
          "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(path)])
    return path


def test_mix_keeps_the_films_own_sound_at_full_level_with_the_music_under_it(tmp_path):
    video = _speaking_clip(tmp_path / "v.mp4")
    music = _tone(tmp_path / "m.mp3", 2000, 2.0)
    voice_before = _band(video, 440)
    out, muxed = _mux(tmp_path, video, music, audio_mode="mix", audio_fill="loop", music_volume=0.3)
    assert out["metadata"]["audio_mode"] == "mix"
    voice, bed = _band(muxed, 440), _band(muxed, 2000)
    # The voice is not halved (amix's default) and not replaced.
    assert voice == pytest.approx(voice_before, rel=0.15)
    # The bed is there for the whole film (the 2s track loops under 4s), clearly below the voice.
    assert 0.1 * voice < bed < 0.8 * voice


def test_mix_does_not_move_the_films_sound_against_its_picture(tmp_path):
    # The limiter's look-ahead delayed the mixed sound by 5ms until its latency was compensated.
    video = _marker_clip(tmp_path / "marker.mp4", secs=4.0)
    music = _tone(tmp_path / "m.mp3", 300, 2.0, volume=0.2)
    before = _beeps(video)[0]
    _, muxed = _mux(tmp_path, video, music, audio_mode="mix", audio_fill="loop", music_volume=0.3)
    assert _beeps(muxed)[0] == pytest.approx(before, abs=0.001)
    assert _offsets_ms(muxed)[0] == _offsets_ms(video)[0]


def test_replace_drops_the_films_own_sound_which_is_why_the_caller_must_ask_for_mix(tmp_path):
    video = _speaking_clip(tmp_path / "v.mp4")
    music = _tone(tmp_path / "m.mp3", 2000, 2.0)
    _, muxed = _mux(tmp_path, video, music, audio_fill="loop")
    voice, bed = _band(muxed, 440), _band(muxed, 2000)
    assert bed > 0.01 and voice < 0.1 * bed


def test_mix_of_two_loud_sources_does_not_clip(tmp_path):
    video = _speaking_clip(tmp_path / "v.mp4")
    music = _tone(tmp_path / "m.mp3", 2000, 4.0, volume=1.0)
    _, muxed = _mux(tmp_path, video, music, audio_mode="mix", audio_fill="loop", music_volume=1.0, video_volume=2.0)
    peak = max(abs(s) for s in _pcm(muxed))
    assert peak < 32767, "the mix reached full scale"


def test_mix_on_a_silent_video_lays_the_music_as_its_audio(tmp_path):
    video = tmp_path / "silent.mp4"
    _run(["-f", "lavfi", "-i", "color=black:size=320x180:rate=24:duration=4",
          "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)])
    music = _tone(tmp_path / "m.mp3", 2000, 2.0)
    out, muxed = _mux(tmp_path, video, music, audio_mode="mix", audio_fill="loop", music_volume=0.3)
    assert out["metadata"]["audio_mode"] == "replace"
    # At full level, not at the 0.3 it would sit under a film's own sound.
    full = _band(_mux_plain(tmp_path, video, music), 2000)
    assert _band(muxed, 2000) == pytest.approx(full, rel=0.1)
