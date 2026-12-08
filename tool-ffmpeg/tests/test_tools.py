"""Unit tests for ffmpeg-concat. Mock the SDK helpers so tests are
hermetic — no real ffmpeg, no network. The integration smoke test
(``test_server.py``) covers the full FastAPI dispatch path.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from livepeer_tool_sdk.errors import ToolError
from livepeer_tool_sdk import sdk
from livepeer_tool_sdk.registry import reset_registry_for_tests
from livepeer_tool_ffmpeg import tool_app  # noqa: F401 — register tools
from livepeer_tool_ffmpeg.tools import (
    ffmpeg_audio_mix,
    ffmpeg_burn_subtitles,
    ffmpeg_concat,
    ffmpeg_export,
    ffmpeg_grid,
    ffmpeg_loop,
    ffmpeg_mux,
    ffmpeg_overlay,
    ffmpeg_reframe,
    ffmpeg_trim,
    _cues_to_srt,
    _to_srt_time,
    _color_to_bgr,
    _build_overlay_chain,
    _build_sendcmd_script,
    ffmpeg_colorgrade,
    _build_colorgrade_filter,
)


@pytest.fixture(autouse=True)
def _ensure_ffmpeg_tools_registered():
    """Re-register the ffmpeg tools if another package's suite cleared them.

    `_REGISTRY` is module-level global state in the tool SDK, and tool-sdk's own
    tests call `reset_registry_for_tests()` in their fixtures. Running the
    packages in ONE pytest invocation — which is what adding tool-ffmpeg to the
    tool-host CI workflow does — therefore leaves the registry empty for whichever
    suite runs second, and every test here that reads a ToolDef back fails with a
    bare `StopIteration`.

    Latent until now because tool-ffmpeg ran alone. Two of the tests it breaks
    (`*_bare_call_passes_validation`) predate this fixture, so the fragility is
    the shared-global's, not theirs.

    A plain re-import cannot fix it — the module is already in `sys.modules`, so
    the `@tool` decorators do not run again. `reload` re-executes them, and is
    safe precisely because the registry is empty (the decorator refuses a
    duplicate name).
    """
    from livepeer_tool_sdk.registry import get_registered_tools

    if not any(t.name == "ffmpeg-concat" for t in get_registered_tools()):
        import importlib

        from livepeer_tool_ffmpeg import tools as _tools

        importlib.reload(_tools)
    yield




@pytest.fixture(autouse=True)
def _reset_after_test():
    yield
    # Don't wipe the registry between tests — tool_app holds it.


def _fake_inputs(work_dir: Path, count: int) -> list[Path]:
    inputs_dir = work_dir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i in range(count):
        p = inputs_dir / f"input-{i}.mp4"
        # 2 KB of bytes — passes the >1024 size check after fake encode
        p.write_bytes(b"x" * 2048)
        paths.append(p)
    return paths


def _fake_run_ffmpeg(work_dir: Path, output_size: int | None = 4096):
    """Write dummy intermediates and a configurable final output."""

    def runner(args, *, timeout_s=300.0):
        out = Path(args[-1])
        size = output_size if out == work_dir / "out.mp4" else 4096
        if size is not None:
            out.write_bytes(b"\x00" * size)

    return runner


def test_ffmpeg_concat_two_clips_cut(tmp_path):
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 2)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_fake_run_ffmpeg(work_dir)):
        result = ffmpeg_concat(
            params={"clips": ["https://x/a.mp4", "https://x/b.mp4"]},
            work_dir=work_dir,
            auth={},
        )

    assert result["output"] == "out.mp4"
    assert result["metadata"]["format"] == "mp4"
    assert result["metadata"]["clip_count"] == 2
    assert result["metadata"]["transition"] == "cut"
    assert result["metadata"]["size_bytes"] == 4096


def test_ffmpeg_concat_three_clips_cut_works(tmp_path):
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 3)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_fake_run_ffmpeg(work_dir)):
        result = ffmpeg_concat(
            params={
                "clips": ["https://x/a.mp4", "https://x/b.mp4", "https://x/c.mp4"],
                "transition": "cut",
            },
            work_dir=work_dir,
            auth={},
        )

    assert result["metadata"]["clip_count"] == 3


def test_ffmpeg_concat_too_small_output_raises(tmp_path):
    """If ffmpeg writes a sub-1KB file we treat it as a failure."""
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 2)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_fake_run_ffmpeg(work_dir, output_size=100)):
        with pytest.raises(ToolError) as exc:
            ffmpeg_concat(
                params={"clips": ["https://x/a.mp4", "https://x/b.mp4"]},
                work_dir=work_dir,
                auth={},
            )
        assert exc.value.status == 502
        assert "too small" in exc.value.message


def test_ffmpeg_concat_missing_output_raises(tmp_path):
    """If ffmpeg silently failed to write the output, raise."""
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 2)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_fake_run_ffmpeg(work_dir, output_size=None)):
        with pytest.raises(ToolError, match="missing or too small"):
            ffmpeg_concat(
                params={"clips": ["https://x/a.mp4", "https://x/b.mp4"]},
                work_dir=work_dir,
                auth={},
            )


def test_default_transition_is_cut(tmp_path):
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 2)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_fake_run_ffmpeg(work_dir)):
        result = ffmpeg_concat(
            params={"clips": ["https://x/a.mp4", "https://x/b.mp4"]},
            work_dir=work_dir,
            auth={},
        )
    assert result["metadata"]["transition"] == "cut"


def _recording_runner(calls: list):
    """Fake run_ffmpeg that records args and writes the -y target file."""
    def runner(args, *, timeout_s=300.0):
        calls.append(list(args))
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00" * 4096)
    return runner


def test_ffmpeg_concat_cut_stream_copy_fast_path(tmp_path):
    """When all clips share a copy-safe profile, concat stream-copies
    (one ffmpeg call, `-c copy`, NO libx264 re-encode)."""
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 3)
    calls: list = []
    homog = {
        "vcodec": "h264", "width": 1280, "height": 720, "pix_fmt": "yuv420p",
        "fps": "24/1", "has_audio": True, "acodec": "aac",
        "sample_rate": "48000", "channels": 2, "duration": 5.0,
    }

    def probe(path):
        p = dict(homog)
        if Path(path).name == "cut_video.mp4":
            p["duration"] = 15.0  # 3 clips × 5s — matches the sum
        return p

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", side_effect=probe), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_recording_runner(calls)):
        result = ffmpeg_concat(
            params={"clips": ["https://x/a.mp4"] * 3, "transition": "cut"},
            work_dir=work_dir, auth={},
        )
    assert result["metadata"]["clip_count"] == 3
    # Three ffmpeg calls, none of them a video re-encode: the video stream-copy
    # (audio dropped), one audio decode + single AAC encode, and the copy mux.
    assert len(calls) == 3
    video, audio, mux = calls
    assert "-c" in video and "copy" in video and "-an" in video
    assert "-filter_complex" in audio and "concat=n=3:v=0:a=1" in audio[audio.index("-filter_complex") + 1]
    assert audio[audio.index("-c:a") + 1] == "aac"
    assert mux[mux.index("-c") + 1] == "copy" and "-map" in mux
    assert not any("libx264" in a for c in calls for a in c)


def test_ffmpeg_concat_cut_reencode_fallback_on_mismatch(tmp_path):
    """Mixed resolution / codec / missing-audio clips fall back to
    per-clip normalize (libx264 + scale/pad, silent audio synthesized)
    then a stream-copy concat — instead of 502-ing like the old filter
    concat did."""
    work_dir = tmp_path
    inputs = _fake_inputs(work_dir, 3)
    calls: list = []
    profs = iter([
        {"vcodec": "h264", "width": 1280, "height": 720, "pix_fmt": "yuv420p",
         "fps": "24/1", "has_audio": True, "acodec": "aac",
         "sample_rate": "48000", "channels": 2, "duration": 5.0},
        # no audio + smaller — the case the old filter concat crashed on
        {"vcodec": "h264", "width": 1024, "height": 576, "pix_fmt": "yuv420p",
         "fps": "24/1", "has_audio": False, "acodec": None,
         "sample_rate": None, "channels": None, "duration": 3.0},
        # different codec + fps + resolution
        {"vcodec": "vp9", "width": 1920, "height": 1080, "pix_fmt": "yuv420p",
         "fps": "30/1", "has_audio": True, "acodec": "opus",
         "sample_rate": "48000", "channels": 2, "duration": 4.0},
    ])

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", side_effect=lambda p: next(profs, {"video_duration": 4.0})), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=_recording_runner(calls)):
        result = ffmpeg_concat(
            params={"clips": ["https://x/a.mp4"] * 3, "transition": "cut"},
            work_dir=work_dir, auth={},
        )
    assert result["metadata"]["clip_count"] == 3
    # 3 per-clip normalize passes + video stream-copy + audio join + mux = 6.
    assert len(calls) == 6
    normalize_calls = calls[:3]
    assert all(any("libx264" in a for a in c) for c in normalize_calls)
    assert all(any("scale=" in a for a in c) for c in normalize_calls)
    # normalized clips are video-only: audio is joined separately
    assert all("-an" in c for c in normalize_calls)
    # the audio-less clip becomes a generated silent segment in the audio join
    assert any("anullsrc" in a for a in calls[4])
    # final video stitch is a stream copy of the normalized clips
    assert "-c" in calls[3] and "copy" in calls[3]
    # normalized to the max dimensions (1920×1080), even
    assert any("1920:1080" in a for a in normalize_calls[0])


# ── A2 tools — unit tests ─────────────────────────────────────────


def _patched(target_tool, work_dir, fake_inputs, output_name="out.mp4"):
    """Helper: stand up sdk.fetch_inputs + sdk.run_ffmpeg patches.

    Writes a 4 KB file at ``work_dir/output_name`` so the size guard passes.
    """
    def runner(args, *, timeout_s=300.0):
        out = work_dir / output_name
        out.write_bytes(b"\x00" * 4096)

    return (
        patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=fake_inputs),
        patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner),
    )


# ─ ffmpeg-trim ─

def test_trim_with_end_sec(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_trim, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_trim(
            params={"source_url": "https://x/v.mp4", "start_sec": 1.0, "end_sec": 5.0},
            work_dir=tmp_path,
            auth={},
        )
    assert out["output"] == "out.mp4"
    assert out["metadata"]["start_sec"] == 1.0
    assert out["metadata"]["end_sec"] == 5.0


def test_trim_with_duration(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_trim, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_trim(
            params={"source_url": "https://x/v.mp4", "start_sec": 0.5, "duration_sec": 2.0},
            work_dir=tmp_path,
            auth={},
        )
    assert out["metadata"]["duration_sec"] == 2.0


def test_trim_requires_exactly_one_window_param(tmp_path):
    with pytest.raises(ToolError, match="exactly one"):
        ffmpeg_trim(
            params={"source_url": "https://x/v.mp4", "start_sec": 0, "end_sec": 5, "duration_sec": 5},
            work_dir=tmp_path, auth={},
        )
    with pytest.raises(ToolError, match="exactly one"):
        ffmpeg_trim(
            params={"source_url": "https://x/v.mp4", "start_sec": 0},
            work_dir=tmp_path, auth={},
        )


def test_trim_end_must_be_after_start(tmp_path):
    with pytest.raises(ToolError, match="must be greater than"):
        ffmpeg_trim(
            params={"source_url": "https://x/v.mp4", "start_sec": 5, "end_sec": 4},
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-overlay ─

def test_overlay_default_position(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_overlay, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_overlay(
            params={"base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png"},
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["position"] == "bottom-right"
    assert out["metadata"]["scale"] == 0.2
    assert out["metadata"]["opacity"] == 1.0


def test_overlay_unknown_position(tmp_path):
    with pytest.raises(ToolError, match="unknown position"):
        ffmpeg_overlay(
            params={
                "base_url": "https://x/b.mp4",
                "overlay_url": "https://x/o.png",
                "position": "diagonal",
            },
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-overlay: timed + positioned PiP (RC-2) ─
# The GTM field test could not place an overlay at 8.55s or at an arbitrary x/y —
# only a fixed corner anchor for the full duration. These lock the additive
# start/end + x/y behavior, and prove the no-new-params path stays byte-identical.

def test_overlay_chain_default_is_unchanged():
    # With no new params, the filter string must be exactly what shipped before —
    # existing ffmpeg-overlay calls must be byte-identical (no regression).
    chain = _build_overlay_chain(scale=0.2, opacity=1.0, position="bottom-right", padding=16)
    assert chain == (
        "[1:v]scale=iw*0.2:-1,format=rgba,colorchannelmixer=aa=1.0[ov];"
        "[0:v][ov]overlay=main_w-overlay_w-16:main_h-overlay_h-16:format=auto[v]"
    )


def test_overlay_chain_xy_overrides_anchor():
    chain = _build_overlay_chain(
        scale=0.2, opacity=1.0, position="bottom-right", padding=16, x=0.5, y=0.25
    )
    # x/y are normalized and kept in-bounds via (main_w-overlay_w)*x; anchor ignored.
    assert "(main_w-overlay_w)*0.5:(main_h-overlay_h)*0.25" in chain
    assert "main_w-overlay_w-16" not in chain


def test_overlay_chain_timed_window():
    chain = _build_overlay_chain(
        scale=0.2, opacity=1.0, position="bottom-right", padding=16,
        start_sec=8.55, end_sec=12.0,
    )
    assert "enable='between(t,8.55,12.0)'" in chain


def test_overlay_chain_open_ended_window():
    chain = _build_overlay_chain(
        scale=0.2, opacity=1.0, position="bottom-right", padding=16, start_sec=8.55,
    )
    assert "enable='gte(t,8.55)'" in chain


def test_overlay_timed_positioned_metadata(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_overlay, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_overlay(
            params={
                "base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png",
                "x": 0.5, "y": 0.25, "start_sec": 8.55, "end_sec": 12.0,
            },
            work_dir=tmp_path, auth={},
        )
    md = out["metadata"]
    assert md["x"] == 0.5 and md["y"] == 0.25
    assert md["start_sec"] == 8.55 and md["end_sec"] == 12.0


def test_overlay_invalid_xy_rejected(tmp_path):
    with pytest.raises(ToolError, match="x/y"):
        ffmpeg_overlay(
            params={"base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png", "x": 1.5},
            work_dir=tmp_path, auth={},
        )


def test_overlay_invalid_window_rejected(tmp_path):
    with pytest.raises(ToolError, match="end_sec"):
        ffmpeg_overlay(
            params={
                "base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png",
                "start_sec": 10.0, "end_sec": 5.0,
            },
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-colorgrade (RC-4) ─
# The GTM field test found no colour-grading capability among the tool caps.
# This is the smallest self-contained add: a new @tool over ffmpeg's LGPL `eq`.

def test_colorgrade_filter_default():
    assert _build_colorgrade_filter(0.0, 1.0, 1.0, 1.0) == (
        "eq=brightness=0.0:contrast=1.0:saturation=1.0:gamma=1.0"
    )


def test_colorgrade_preset_applies(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_colorgrade, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_colorgrade(
            params={"source_url": "https://x/v.mp4", "preset": "bw"},
            work_dir=tmp_path, auth={},
        )
    # bw preset desaturates.
    assert out["metadata"]["saturation"] == 0.0
    assert out["metadata"]["preset"] == "bw"


def test_colorgrade_explicit_overrides_preset(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_colorgrade, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_colorgrade(
            params={"source_url": "https://x/v.mp4", "preset": "warm", "saturation": 2.0},
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["saturation"] == 2.0  # explicit wins over preset


def test_colorgrade_unknown_preset(tmp_path):
    with pytest.raises(ToolError, match="unknown preset"):
        ffmpeg_colorgrade(
            params={"source_url": "https://x/v.mp4", "preset": "nope"},
            work_dir=tmp_path, auth={},
        )


def test_colorgrade_bare_call_passes_validation():
    # All grade params optional — a bare call (source_url only) must validate.
    from livepeer_tool_sdk.registry import get_registered_tools

    td = next(t for t in get_registered_tools() if t.name == "ffmpeg-colorgrade")
    td.validate({"source_url": "https://x/v.mp4"})


# ─ ffmpeg-overlay: subject-tracked overlay (RC-2 S2b) ─
# The field test called this "the demo everyone wants": an overlay that FOLLOWS
# a moving subject. `track` is a keyframed path; ffmpeg `sendcmd` re-positions the
# overlay over time. The client reduces a detector/track sidecar to these points.

def test_sendcmd_script_from_track():
    script = _build_sendcmd_script([(0.0, 0.5, 0.3), (0.5, 0.6, 0.4)])
    assert script.splitlines() == [
        "0.000 [enter] overlay x (W-w)*0.50000, overlay y (H-h)*0.30000;",
        "0.500 [enter] overlay x (W-w)*0.60000, overlay y (H-h)*0.40000;",
    ]


def test_overlay_chain_track_uses_sendcmd():
    chain = _build_overlay_chain(
        scale=0.2, opacity=1.0, position="bottom-right", padding=16,
        sendcmd_path="/w/track.txt",
    )
    assert "sendcmd=f=/w/track.txt" in chain
    assert "[b][ov]overlay=x=0:y=0:format=auto" in chain
    # the anchor position is driven by sendcmd, not a static expr
    assert "main_w-overlay_w-16" not in chain


def test_overlay_track_writes_script_and_renders(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_overlay, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_overlay(
            params={
                "base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png",
                "track": [{"t": 0.0, "x": 0.2, "y": 0.2}, {"t": 1.0, "x": 0.8, "y": 0.7}],
            },
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["track_points"] == 2
    assert (tmp_path / "overlay_track.txt").exists()


def test_overlay_track_rejects_bad_keyframe(tmp_path):
    with pytest.raises(ToolError, match="\\[0,1\\]"):
        ffmpeg_overlay(
            params={
                "base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png",
                "track": [{"t": 0.0, "x": 1.5, "y": 0.2}],
            },
            work_dir=tmp_path, auth={},
        )


def test_overlay_track_rejects_empty(tmp_path):
    with pytest.raises(ToolError, match="track"):
        ffmpeg_overlay(
            params={"base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png", "track": []},
            work_dir=tmp_path, auth={},
        )


def test_overlay_bare_call_passes_validation():
    # RC-2 regression guard: the new x/y/start_sec/end_sec params are OPTIONAL.
    # ToolDef.validate() runs at the dispatch gate BEFORE the handler, and treats
    # a `min` without `default`/`optional` as REQUIRED — so a bare watermark
    # overlay must still validate. (The handler-direct tests above bypass this
    # gate, which is exactly why this test exists.)
    from livepeer_tool_sdk.registry import get_registered_tools

    td = next(t for t in get_registered_tools() if t.name == "ffmpeg-overlay")
    td.validate({"base_url": "https://x/b.mp4", "overlay_url": "https://x/o.png"})


# ─ ffmpeg-export ─

def test_export_video_preset(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_export, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_export(
            params={"source_url": "https://x/v.mp4", "preset": "tiktok-portrait"},
            work_dir=tmp_path, auth={},
        )
    md = out["metadata"]
    assert md["preset"] == "tiktok-portrait"
    assert (md["width"], md["height"]) == (1080, 1920)


def test_export_audio_only_preset(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    # mp3 output → name ends .mp3, not .mp4.
    fp, fr = _patched(ffmpeg_export, tmp_path, inputs, output_name="out.mp3")
    with fp, fr:
        out = ffmpeg_export(
            params={"source_url": "https://x/v.mp4", "preset": "mp3"},
            work_dir=tmp_path, auth={},
        )
    assert out["output"] == "out.mp3"
    assert out["metadata"]["audio_only"] is True


def test_export_unknown_preset(tmp_path):
    with pytest.raises(ToolError, match="unknown preset"):
        ffmpeg_export(
            params={"source_url": "https://x/v.mp4", "preset": "snapchat-foo"},
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-audio-mix ─

def test_audio_mix_two_tracks(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_audio_mix, tmp_path, inputs, output_name="out.mp3")
    with fp, fr:
        out = ffmpeg_audio_mix(
            params={
                "tracks": [
                    {"url": "https://x/a.mp3", "volume": 1.0},
                    {"url": "https://x/b.mp3", "volume": 0.5, "delay_ms": 250},
                ],
            },
            work_dir=tmp_path, auth={},
        )
    assert out["output"] == "out.mp3"
    assert out["metadata"]["track_count"] == 2


def test_audio_mix_rejects_zero_tracks(tmp_path):
    with pytest.raises(ToolError, match="1-8 entries"):
        ffmpeg_audio_mix(params={"tracks": []}, work_dir=tmp_path, auth={})


# ─ ffmpeg-loop ─

def test_loop_count_ok(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_loop, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_loop(
            params={"source_url": "https://x/v.mp4", "count": 3},
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["count"] == 3


def test_loop_target_duration_ok(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_loop, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_loop(
            params={"source_url": "https://x/v.mp4", "target_duration_sec": 12.0},
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["target_duration_sec"] == 12.0


def test_loop_requires_exactly_one_mode(tmp_path):
    with pytest.raises(ToolError, match="exactly one"):
        ffmpeg_loop(
            params={"source_url": "https://x/v.mp4", "count": 3, "target_duration_sec": 12.0},
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-burn-subtitles ─

def test_subs_inline_cues(tmp_path):
    inputs = _fake_inputs(tmp_path, 1)
    fp, fr = _patched(ffmpeg_burn_subtitles, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_burn_subtitles(
            params={
                "source_url": "https://x/v.mp4",
                "cues": [
                    {"start_sec": 0.0, "end_sec": 1.5, "text": "Hello"},
                    {"start_sec": 1.5, "end_sec": 3.0, "text": "World"},
                ],
            },
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["cue_count"] == 2


def test_subs_requires_exactly_one_source(tmp_path):
    with pytest.raises(ToolError, match="exactly one"):
        ffmpeg_burn_subtitles(
            params={
                "source_url": "https://x/v.mp4",
                "srt_url": "https://x/s.srt",
                "cues": [{"start_sec": 0, "end_sec": 1, "text": "x"}],
            },
            work_dir=tmp_path, auth={},
        )


def test_subs_rejects_unsafe_color(tmp_path):
    with pytest.raises(ToolError, match="unsafe characters"):
        ffmpeg_burn_subtitles(
            params={
                "source_url": "https://x/v.mp4",
                "cues": [{"start_sec": 0, "end_sec": 1, "text": "x"}],
                "font_color": "white,red",
            },
            work_dir=tmp_path, auth={},
        )


def _burn_vf(tmp_path, text):
    """Run ffmpeg-burn-subtitles on one inline cue; return the -vf filter string."""
    from livepeer_tool_ffmpeg.tools import ffmpeg_burn_subtitles as burn
    inputs = _fake_inputs(tmp_path, 1)
    seen = {}

    def runner(args, *, timeout_s=300.0):
        seen["args"] = args
        (tmp_path / "out.mp4").write_bytes(b"\x00" * 4096)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        burn(
            params={
                "source_url": "https://x/v.mp4",
                "cues": [{"start_sec": 0, "end_sec": 2, "text": text}],
            },
            work_dir=tmp_path, auth={},
        )
    args = seen["args"]
    return args[args.index("-vf") + 1]


def test_subs_chinese_cue_gets_a_cjk_font(tmp_path):
    # Without FontName libass falls back to DejaVu, which draws Chinese as boxes.
    assert "FontName=Noto Sans CJK SC," in _burn_vf(tmp_path, "你好，世界 Hello")


def test_subs_font_scan_is_bounded(tmp_path):
    # A huge srt_url file must not be read whole: only the first 256 KB is scanned,
    # so Han text after that point does not change the font choice.
    from livepeer_tool_ffmpeg.tools import ffmpeg_burn_subtitles as burn
    big = tmp_path / "inputs"
    big.mkdir()
    video = big / "v.mp4"
    video.write_bytes(b"\x00" * 16)
    srt = big / "s.bin"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n\n" + "a" * (300 * 1024) + "你好", encoding="utf-8")
    seen = {}

    def runner(args, *, timeout_s=300.0):
        seen["args"] = args
        (tmp_path / "out.mp4").write_bytes(b"\x00" * 4096)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[video, srt]), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        burn(params={"source_url": "https://x/v.mp4", "srt_url": "https://x/s.srt"},
             work_dir=tmp_path, auth={})
    assert "FontName" not in seen["args"][seen["args"].index("-vf") + 1]


def test_subs_latin_cue_keeps_the_default_font(tmp_path):
    assert "FontName" not in _burn_vf(tmp_path, "Hello, world")


def _burn_fade(tmp_path, params):
    """Run ffmpeg-burn-subtitles with fake ffmpeg; return every ffmpeg arg list and the .ass the filter was given."""
    from livepeer_tool_ffmpeg.tools import ffmpeg_burn_subtitles as burn
    inputs = _fake_inputs(tmp_path, 1)
    calls = []

    def runner(args, *, timeout_s=300.0):
        calls.append(args)
        if "-vf" not in args:
            # The .srt -> .ass conversion: what ffmpeg writes for a styled cue.
            Path(args[-1]).write_text(
                "[Script Info]\nPlayResY: 288\n\n[Events]\n"
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:00.50,1:00:00.00,Default,,0,0,0,,{\\an9}{\\b1}Hello, world{\\b0}\n",
                encoding="utf-8",
            )
        else:
            (tmp_path / "out.mp4").write_bytes(b"\x00" * 4096)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        out = burn(params={"source_url": "https://x/v.mp4",
                           "cues": [{"start_sec": 0.5, "end_sec": 3600, "text": "Hello, world"}], **params},
                   work_dir=tmp_path, auth={})
    return calls, out


def test_subs_fade_in_burns_an_ass_with_the_fade_on_each_line(tmp_path):
    calls, out = _burn_fade(tmp_path, {"fade_in_ms": 800})
    convert, burn = calls
    assert convert[:2] == ["-f", "srt"], "the cue file is read as SRT only"
    vf = burn[burn.index("-vf") + 1]
    assert "cues.ass'" in vf
    ass = (tmp_path / "inputs" / "cues.ass").read_text(encoding="utf-8")
    # The fade goes in front of the text; the commas inside the text are untouched.
    assert "Dialogue: 0,0:00:00.50,1:00:00.00,Default,,0,0,0,,{\\fad(800,0)}{\\an9}{\\b1}Hello, world{\\b0}" in ass
    assert out["metadata"]["fade_in_ms"] == 800


def test_subs_without_fade_burns_the_srt_as_before(tmp_path):
    calls, out = _burn_fade(tmp_path, {})
    assert len(calls) == 1
    assert "cues.srt'" in calls[0][calls[0].index("-vf") + 1]
    assert out["metadata"]["fade_in_ms"] == 0


@pytest.mark.parametrize("bad", [-1, 5001])
def test_subs_fade_in_out_of_range_is_refused(tmp_path, bad):
    with pytest.raises(ToolError, match="fade_in_ms"):
        ffmpeg_burn_subtitles(
            params={"source_url": "https://x/v.mp4", "cues": [{"start_sec": 0, "end_sec": 1, "text": "x"}], "fade_in_ms": bad},
            work_dir=tmp_path, auth={},
        )


@pytest.mark.parametrize("text,font", [
    ("你好，世界", "Noto Sans CJK SC"),
    ("歡迎來到", "Noto Sans CJK SC"),
    ("こんにちは世界", "Noto Sans CJK JP"),
    ("漢字とカタカナ", "Noto Sans CJK JP"),
    ("안녕하세요", "Noto Sans CJK KR"),
    ("Hello 世界", "Noto Sans CJK SC"),
    ("ｶﾀｶﾅ", "Noto Sans CJK JP"),
    ("ㄅㄆㄇ", "Noto Sans CJK SC"),
    ("豈", "Noto Sans CJK SC"),
    ("𪜀", "Noto Sans CJK SC"),
    ("ᅡᅢ", "Noto Sans CJK KR"),
    ("东京都知事的发布" * 6 + "の", "Noto Sans CJK SC"),
    ("东京都知事的发布" * 6 + "Naver 네이버", "Noto Sans CJK SC"),
    ("東京都知事の発表", "Noto Sans CJK JP"),
    ("・ー", None),
    ("Hello, world", None),
    ("Café déjà vu", None),
    ("", None),
])
def test_caption_font_by_script(text, font):
    from livepeer_tool_ffmpeg.tools import _caption_font
    assert _caption_font(text) == font


def test_cues_to_srt_format():
    cues = [
        {"start_sec": 0.0, "end_sec": 1.5, "text": "Hello"},
        {"start_sec": 1.5, "end_sec": 3.25, "text": "World"},
    ]
    srt = _cues_to_srt(cues)
    assert "00:00:00,000 --> 00:00:01,500" in srt
    assert "00:00:01,500 --> 00:00:03,250" in srt
    assert "Hello" in srt and "World" in srt


def test_cues_to_srt_rejects_bad_window():
    with pytest.raises(ToolError, match="must be > start_sec"):
        _cues_to_srt([{"start_sec": 1, "end_sec": 1, "text": "x"}])


@pytest.mark.parametrize(
    "cue, why",
    [
        ({"start": 0, "end": 1, "text": "x"}, "missing start_sec, end_sec"),
        ({"start_sec": 0, "end_sec": 1}, "missing text"),
        ({"start_sec": "a", "end_sec": 1, "text": "x"}, "must be numbers"),
        ({"start_sec": -1, "end_sec": 1, "text": "x"}, "0 or more"),
        ("00:00 hello", "must be an object"),
    ],
)
def test_cues_to_srt_malformed_cue_is_400_not_500(cue, why):
    # Prod 2026-11-12: cues as {start, end, text} crashed the runner with
    # "unhandled tool error: 'start_sec'" (HTTP 500). It must be a 400 naming the fix.
    with pytest.raises(ToolError, match=why) as e:
        _cues_to_srt([cue])
    assert e.value.status == 400


def test_cues_to_srt_rejects_empty_list():
    with pytest.raises(ToolError, match="non-empty list") as e:
        _cues_to_srt([])
    assert e.value.status == 400


def test_subs_malformed_cues_refused_before_fetch(tmp_path):
    # A bad request is refused before the source video is downloaded.
    def _no_fetch(*_a, **_k):
        raise AssertionError("fetch_inputs must not run for malformed cues")

    with patch.object(sdk, "fetch_inputs", side_effect=_no_fetch):
        with pytest.raises(ToolError, match="missing start_sec") as e:
            ffmpeg_burn_subtitles(
                params={"source_url": "https://x/v.mp4", "cues": [{"start": 0, "end": 1, "text": "x"}]},
                work_dir=tmp_path, auth={},
            )
    assert e.value.status == 400


def test_to_srt_time():
    assert _to_srt_time(0.0) == "00:00:00,000"
    assert _to_srt_time(3661.250) == "01:01:01,250"


def test_color_to_bgr_known():
    # libass uses BGR — yellow is 00FFFF (no red, full green+blue).
    assert _color_to_bgr("yellow") == "00FFFF"


def test_color_to_bgr_unknown_falls_back_to_white():
    assert _color_to_bgr("not-a-color") == "FFFFFF"


# ─ ffmpeg-grid ─

def test_grid_two_items(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_grid, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_grid(
            params={
                "items": ["https://x/a.mp4", "https://x/b.mp4"],
                "columns": 2,
            },
            work_dir=tmp_path, auth={},
        )
    md = out["metadata"]
    assert md["item_count"] == 2
    assert md["columns"] == 2
    assert md["rows"] == 1


def test_grid_three_items_pads_blank(tmp_path):
    """3 items in 2 columns → 2 rows, 1 blank slot synthesized."""
    inputs = _fake_inputs(tmp_path, 3)
    fp, fr = _patched(ffmpeg_grid, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_grid(
            params={
                "items": ["https://x/a.mp4", "https://x/b.mp4", "https://x/c.mp4"],
                "columns": 2,
            },
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["item_count"] == 3
    assert out["metadata"]["rows"] == 2


def test_grid_rejects_one_item(tmp_path):
    with pytest.raises(ToolError, match="2-16"):
        ffmpeg_grid(
            params={"items": ["https://x/a.mp4"]},
            work_dir=tmp_path, auth={},
        )


def test_grid_rejects_unsafe_background(tmp_path):
    with pytest.raises(ToolError, match="valid FFmpeg color"):
        ffmpeg_grid(
            params={
                "items": ["https://x/a.mp4", "https://x/b.mp4"],
                "background": "black,red",
            },
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-mux ─

def test_mux_replace_default(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_mux, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_mux(
            params={"video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"},
            work_dir=tmp_path, auth={},
        )
    assert out["output"] == "out.mp4"
    assert out["metadata"]["audio_mode"] == "replace"


def test_mux_mix_mode(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_mux, tmp_path, inputs)
    with fp, fr, patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value={"has_audio": True}):
        out = ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_mode": "mix",
                "music_volume": 0.4,
                "video_volume": 1.0,
            },
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["audio_mode"] == "mix"
    assert out["metadata"]["music_volume"] == 0.4


def test_mux_unknown_mode(tmp_path):
    with pytest.raises(ToolError, match="unknown audio_mode"):
        ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_mode": "nope",
            },
            work_dir=tmp_path, auth={},
        )


def test_mux_replace_with_volume_uses_filter_path(tmp_path):
    """Replacing audio with non-1.0 music_volume hits the filter_complex
    branch, not the simple stream-copy path. Verify the call still works.
    """
    inputs = _fake_inputs(tmp_path, 2)
    fp, fr = _patched(ffmpeg_mux, tmp_path, inputs)
    with fp, fr:
        out = ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_mode": "replace",
                "music_volume": 0.6,
            },
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["audio_mode"] == "replace"
    assert out["metadata"]["music_volume"] == 0.6


def _capture_run(tmp_path):
    """Fake run_ffmpeg that records the args and writes a valid out.mp4."""
    captured: dict = {}

    def runner(args, *, timeout_s=300.0):
        captured["args"] = list(args)
        (tmp_path / "out.mp4").write_bytes(b"\x00" * 4096)

    return captured, runner


def test_mux_default_audio_fill_is_none_and_plain(tmp_path):
    """Back-compat: no audio_fill → no apad / -stream_loop in the args."""
    inputs = _fake_inputs(tmp_path, 2)
    captured, runner = _capture_run(tmp_path)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        out = ffmpeg_mux(
            params={"video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3"},
            work_dir=tmp_path, auth={},
        )
    joined = " ".join(captured["args"])
    assert "apad" not in joined
    assert "-stream_loop" not in captured["args"]
    assert out["metadata"]["audio_fill"] == "none"


def test_mux_audio_fill_loop_bounds_the_added_audio(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    captured, runner = _capture_run(tmp_path)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value={"video_duration": 5}), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        out = ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_fill": "loop",
                "shortest": False,
            },
            work_dir=tmp_path, auth={},
        )
    args = captured["args"]
    assert "-stream_loop" in args and "-1" in args
    assert "atrim=end=5.000000" in args[args.index("-filter_complex") + 1]
    assert out["metadata"]["audio_fill"] == "loop"


def test_mux_audio_fill_pad_uses_apad(tmp_path):
    inputs = _fake_inputs(tmp_path, 2)
    captured, runner = _capture_run(tmp_path)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value={"video_duration": 5}), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        out = ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_fill": "pad",
            },
            work_dir=tmp_path, auth={},
        )
    assert "apad" in " ".join(captured["args"])
    assert "atrim=end=5.000000" in " ".join(captured["args"])
    assert out["metadata"]["audio_fill"] == "pad"


def test_mux_audio_fill_loop_in_mix_mode(tmp_path):
    """loop also applies in mix mode (music bed under the existing track)."""
    inputs = _fake_inputs(tmp_path, 2)
    captured, runner = _capture_run(tmp_path)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value={"has_audio": True, "video_duration": 5}), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_mode": "mix",
                "audio_fill": "loop",
            },
            work_dir=tmp_path, auth={},
        )
    assert "-stream_loop" in captured["args"]
    # LPA-541: the legs are summed, not halved, and the sum is limited so speech plus a bed cannot clip.
    graph = captured["args"][captured["args"].index("-filter_complex") + 1]
    assert "amix=inputs=2:duration=longest:dropout_transition=2:normalize=0,alimiter=limit=0.95:latency=1" in graph


def test_mux_mix_on_a_video_with_no_audio_lays_the_track_as_its_audio(tmp_path):
    """LPA-541: mix has nothing to mix under on a silent video, so it runs as replace and says so."""
    inputs = _fake_inputs(tmp_path, 2)
    captured, runner = _capture_run(tmp_path)
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value={"has_audio": False, "video_duration": 5}), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        out = ffmpeg_mux(
            params={"video_url": "https://x/v.mp4", "audio_url": "https://x/a.mp3", "audio_mode": "mix",
                    "audio_fill": "loop", "music_volume": 0.3},
            work_dir=tmp_path, auth={},
        )
    assert out["metadata"]["audio_mode"] == "replace"
    # At full level: 0.3 was how far to sit under the film's sound, and there is none.
    assert out["metadata"]["music_volume"] == 1.0
    assert "amix" not in " ".join(captured["args"]) and "-stream_loop" in captured["args"]


def test_mux_unknown_audio_fill(tmp_path):
    with pytest.raises(ToolError, match="unknown audio_fill"):
        ffmpeg_mux(
            params={
                "video_url": "https://x/v.mp4",
                "audio_url": "https://x/a.mp3",
                "audio_fill": "nope",
            },
            work_dir=tmp_path, auth={},
        )


# ─ ffmpeg-grid: filter-graph geometry (regression) ─
#
# ffmpeg-grid was 0-for-8 in production (6 real attempts + 2 by hand on
# 2026-08-06), every one dying with:
#
#   [Parsed_pad_1] Padded dimensions cannot be smaller than input dimensions.
#   ffmpeg exited 234
#
# Cause: tile_h = int(tile_w * 9 / 16) = int(540 * 9 / 16) = 303 — an ODD
# number. `scale=540:303:force_original_aspect_ratio=decrease` must land on
# even dimensions for yuv420p, so ffmpeg rounds the scaled height UP to 304,
# and the very next filter, `pad=540:303`, is then smaller than its own input.
# Deterministic for every input, at any aspect ratio (reproduced locally with
# both a 16:9 and a 4:3 pair).
#
# The existing grid tests above mock run_ffmpeg and assert only metadata, so
# they passed throughout. These assert the geometry of the filter graph that
# ffmpeg actually receives.

def _captured_grid_filter(tmp_path, n_items, **params):
    """Run ffmpeg_grid with ffmpeg mocked and return its -filter_complex string."""
    inputs = _fake_inputs(tmp_path, n_items)
    seen = {}

    def runner(args, *, timeout_s=300.0):
        seen["args"] = args
        (tmp_path / "out.mp4").write_bytes(b"\x00" * 4096)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=inputs), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=runner):
        ffmpeg_grid(
            params={"items": [f"https://x/{i}.mp4" for i in range(n_items)], **params},
            work_dir=tmp_path, auth={},
        )
    args = seen["args"]
    return args[args.index("-filter_complex") + 1]


@pytest.mark.parametrize(("reported", "time_base", "expected"), [
    ("1000/1", "1/1000", 25),
    ("240/1", "1/15360", 240),
])
def test_grid_frame_rate_distinguishes_video_from_timestamp_clock(tmp_path, reported, time_base, expected):
    profile = {
        "format_name": "matroska,webm", "is_still": False,
        "avg_fps": reported, "time_base": time_base,
    }
    with patch("livepeer_tool_ffmpeg.tools._probe_stream", return_value=profile):
        chain = _captured_grid_filter(tmp_path, 2)
    assert f",fps={expected}," in chain


def test_grid_tile_dimensions_are_even(tmp_path):
    """yuv420p needs even dimensions; an odd pad target crashes ffmpeg."""
    chain = _captured_grid_filter(tmp_path, 2, columns=2)
    pads = re.findall(r"pad=(\d+):(\d+)", chain)
    assert pads, f"no pad filter found in: {chain}"
    for w, h in pads:
        assert int(w) % 2 == 0, f"odd pad width {w} in {chain}"
        assert int(h) % 2 == 0, f"odd pad height {h} in {chain}"


def test_grid_scale_forces_even_output(tmp_path):
    """Without force_divisible_by=2, scale rounds up past the pad target."""
    chain = _captured_grid_filter(tmp_path, 2, columns=2)
    for scale in re.findall(r"scale=\d+:\d+:force_original_aspect_ratio=decrease[^,\[]*", chain):
        assert "force_divisible_by=2" in scale, f"scale may round past pad: {scale}"


def test_grid_pad_target_never_smaller_than_scale_target(tmp_path):
    """The exact failure: pad must be >= the scale box it follows."""
    chain = _captured_grid_filter(tmp_path, 2, columns=2)
    pairs = re.findall(r"scale=(\d+):(\d+):[^,]*,pad=(\d+):(\d+)", chain)
    assert pairs, f"no scale->pad pair found in: {chain}"
    for sw, sh, pw, ph in pairs:
        assert int(pw) >= int(sw), f"pad width {pw} < scale width {sw}"
        assert int(ph) >= int(sh), f"pad height {ph} < scale height {sh}"


def test_grid_custom_tile_width_stays_even(tmp_path):
    """An odd caller-supplied tile_width must not reintroduce the crash."""
    chain = _captured_grid_filter(tmp_path, 2, columns=2, tile_width=541)
    for w, h in re.findall(r"pad=(\d+):(\d+)", chain):
        assert int(w) % 2 == 0 and int(h) % 2 == 0, f"odd tile from tile_width=541: {chain}"


def test_no_dref_enable_in_ffmpeg_args():
    """H2 residual guard: a mov/mp4 external-data-reference (`dref`) is a local
    file-read that the format-name allow-list cannot catch — it is closed only
    by ffmpeg's `enable_drefs=0` default. Assert no tool ever turns it on (nor
    the sibling `use_absolute_path`), so a future edit can't silently reopen it.
    Scans non-comment source across the ffmpeg-arg-building packages.
    """
    project = Path(__file__).resolve().parents[1]
    roots = [project / "src", project / "tool-sdk" / "src"]
    offenders = []
    for root in roots:
        assert root.is_dir(), root
        for py in root.rglob("*.py"):
            for lineno, line in enumerate(py.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]  # drop comments (doc mentions it)
                if "enable_drefs" in code or "use_absolute_path" in code:
                    offenders.append(f"{py}:{lineno}: {line.strip()}")
    assert not offenders, "ffmpeg dref/external-ref option enabled:\n" + "\n".join(offenders)


# ───────────────────────────────────────────────────────────────────────────
# A missing media input must be a clean 400, never a KeyError→500.
#
# Every handler below used to read one hardcoded key with a bare subscript. A
# caller who omitted it — or who sent the URL under an equivalent name — got a
# `KeyError`, which the server's catch-all turns into an opaque
# `HTTP 500 "internal error"`. The orchestrator then reports that as
# "No orchestrator available for capability 'x'", which reads as a CAPACITY
# problem, so the client retries a call that can never succeed.
#
# Measured on production 2026-09-19 before the fix: ffmpeg-reframe 2-of-7,
# ffmpeg-trim 1-of-5, ffmpeg-overlay 0-of-3, every failure
# `unhandled tool error: '<field>'`.
#
# `sdk.resolve_media_input` was written for precisely this and has been used by
# tool-yolo since the two-day outage named in its docstring. These tests pin
# that the ffmpeg family now uses it too.

_MEDIA_REQUIRED = [
    (ffmpeg_trim, {"start_sec": 0}, "a video URL"),
    (ffmpeg_export, {"preset": "1080p"}, "a video URL"),
    (ffmpeg_loop, {"count": 2}, "a video URL"),
    (ffmpeg_burn_subtitles, {"srt_url": "https://e/x.srt"}, "a video URL"),
    (ffmpeg_overlay, {"overlay_url": "https://e/logo.png"}, "a base clip URL"),
    (ffmpeg_mux, {"audio_url": "https://e/a.mp3"}, "a video URL"),
]


@pytest.mark.parametrize("fn,params,label", _MEDIA_REQUIRED)
def test_missing_media_raises_tool_error_not_key_error(fn, params, label, tmp_path):
    with pytest.raises(ToolError) as exc:
        fn(dict(params), tmp_path, {})
    # 400, not the 500 a KeyError produces — that status is the whole point:
    # a 4xx is the caller's to fix and is not retried as a capacity blip.
    assert exc.value.status == 400
    assert "missing input" in str(exc.value)
    # And it names what to send, rather than leaking a field name from a stack.
    assert label in str(exc.value)


@pytest.mark.parametrize(
    "fn,params",
    [
        (ffmpeg_trim, {"video_url": "https://e/in.mp4", "start_sec": 0}),
        (ffmpeg_export, {"url": "https://e/in.mp4", "preset": "1080p"}),
        (ffmpeg_mux, {"source_url": "https://e/in.mp4", "audio_url": "https://e/a.mp3"}),
    ],
)
def test_accepts_the_equivalent_key_a_caller_may_send(fn, params, tmp_path):
    # The other half of resolve_media_input, and the reason a schema `required`
    # flag would have been the wrong fix for these: the MCP surfaces are not
    # consistent about the name. `run_capability` sends `source_url`,
    # `create_media` sends `image_url`/`video_url`, and some callers send `url`.
    # Reaching ffmpeg at all is enough here — it must NOT raise "missing input".
    with patch.object(sdk, "fetch_inputs", side_effect=RuntimeError("reached ffmpeg")):
        with pytest.raises((RuntimeError, ToolError)) as exc:
            fn(dict(params), tmp_path, {})
    assert "missing input" not in str(exc.value)


def test_export_without_preset_is_refused_by_the_validator(tmp_path):
    # `preset` is NOT media — there is no alias to resolve — so the schema's own
    # `required` flag is the right place to refuse it. The derivation
    # `ToolDef.validate` falls back to ("a `min` and no `default`") cannot mark
    # an enum required, which is why this was a KeyError→500 too.
    from livepeer_tool_sdk.registry import get_registered_tools

    export = next(t for t in get_registered_tools() if t.name == "ffmpeg-export")
    assert export.schema["preset"].get("required") is True
    # …and the derivation alone would NOT have marked it required, which is the
    # reason the explicit flag is needed: an enum has no `min`.
    assert "min" not in export.schema["preset"]
    assert "default" not in export.schema["preset"]


# ───────────────────────────────────────────────────────────────────────────
# ffmpeg-reframe `fill` = crop | pad | blur (LPA-504)

_REFRAME_CROP_9_16 = (
    "crop=trunc(min(iw\\,ih*9/16)/2)*2:trunc(min(ih\\,iw*16/9)/2)*2:(iw-ow)/2:0"
)


def _run_reframe(tmp_path, params):
    calls: list = []
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs",
               return_value=_fake_inputs(tmp_path, 1)), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg",
               side_effect=_recording_runner(calls)):
        result = ffmpeg_reframe(
            {"source_url": "https://e/in.mp4", **params}, tmp_path, {}
        )
    assert len(calls) == 1
    return result, calls[0]


@pytest.mark.parametrize("params", [{}, {"fill": "crop"}])
def test_reframe_crop_is_todays_behaviour(tmp_path, params):
    result, args = _run_reframe(tmp_path, params)
    assert args[:4] == ["-i", args[1], "-vf", _REFRAME_CROP_9_16]
    assert "-filter_complex" not in args
    assert result["metadata"]["fill"] == "crop"
    assert result["metadata"]["bias"] == "top"


def test_reframe_crop_bias_still_applies(tmp_path):
    _, args = _run_reframe(tmp_path, {"aspect": "1:1", "bias": "bottom"})
    assert args[3].endswith(":(iw-ow)/2:ih-oh")


def test_reframe_pad_builds_centered_pad_on_target_canvas(tmp_path):
    result, args = _run_reframe(tmp_path, {"fill": "pad", "aspect": "16:9"})
    assert args[2] == "-vf"
    assert args[3] == (
        "pad=round(max(iw\\,ih*16/9)/2)*2:round(max(ih\\,iw*9/16)/2)*2"
        ":(ow-iw)/2:(oh-ih)/2:black"
    )
    assert result["metadata"]["fill"] == "pad"


def test_reframe_blur_builds_split_blur_overlay_graph(tmp_path):
    result, args = _run_reframe(tmp_path, {"fill": "blur", "aspect": "9:16"})
    assert "-vf" not in args
    graph = args[args.index("-filter_complex") + 1]
    assert graph.startswith("[0:v]split=3[c][b][f];")
    assert "force_original_aspect_ratio=increase" in graph
    assert "boxblur=20:2" in graph
    assert "pad=" in graph
    assert graph.endswith("[t][f]overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2[v]")
    assert args[args.index("-map") + 1] == "[v]"
    assert "0:a?" in args  # keep the source audio, when there is any
    assert result["metadata"]["fill"] == "blur"


def test_reframe_unknown_fill_is_refused_like_unknown_aspect(tmp_path):
    from livepeer_tool_sdk.registry import get_registered_tools

    reframe = next(t for t in get_registered_tools() if t.name == "ffmpeg-reframe")
    for bad in ({"fill": "stretch"}, {"aspect": "5:7"}):
        with pytest.raises(ToolError) as exc:
            reframe.validate(bad)
        assert exc.value.status == 400
    # And a caller that skips the validator gets the same 400, not a filtergraph.
    with pytest.raises(ToolError) as exc:
        ffmpeg_reframe({"source_url": "https://e/in.mp4", "fill": "stretch"},
                       tmp_path, {})
    assert exc.value.status == 400


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="needs ffmpeg + ffprobe",
)
@pytest.mark.parametrize("fill", ["pad", "blur"])
@pytest.mark.parametrize("aspect,ratio", [("16:9", 16 / 9), ("9:16", 9 / 16)])
def test_reframe_real_ffmpeg_output_has_target_ratio(tmp_path, fill, aspect, ratio):
    src = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=size=320x320:rate=10:duration=1", "-pix_fmt", "yuv420p",
         "-y", str(src)],
        check=True,
    )

    def real_run(args, *, timeout_s=300.0):
        subprocess.run(["ffmpeg", "-v", "error", *args], check=True)

    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[src]), \
         patch("livepeer_tool_ffmpeg.tools.sdk.run_ffmpeg", side_effect=real_run):
        ffmpeg_reframe(
            {"source_url": "https://e/in.mp4", "aspect": aspect, "fill": fill},
            tmp_path, {},
        )
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0", str(tmp_path / "out.mp4")],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    w, h = (int(v) for v in probe.split(","))
    assert w % 2 == 0 and h % 2 == 0
    assert abs(w - h * ratio) <= 1.5 * max(1, ratio), (w, h)
    # The canvas is never smaller than the source on either side.
    assert w >= 320 and h >= 320
