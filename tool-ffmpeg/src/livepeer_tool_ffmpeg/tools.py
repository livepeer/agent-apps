"""Tool implementations.

A1:
  - ffmpeg-concat — stitch N clips with optional transitions.

A2 — finishing toolkit for the agent loop:
  - ffmpeg-trim         — clip a window out of a video
  - ffmpeg-overlay      — overlay image/video (logo / watermark / PiP)
  - ffmpeg-export       — re-encode for a platform spec (ig/tiktok/yt/...)
  - ffmpeg-audio-mix    — mix N audio tracks with per-track gain & delay
  - ffmpeg-audio-arrange — place sections of N audio sources on one timeline
  - ffmpeg-loop         — repeat a clip N times or to a target duration
  - ffmpeg-burn-subtitles — burn .srt or inline cues into the video
  - ffmpeg-grid         — arrange N clips/images in a rows×cols grid
  - ffmpeg-mux          — replace / mux audio onto a video track (final compose)
  - ffmpeg-last-frame   — the final frame of a video as a full-resolution PNG
  - ffmpeg-webp         — encode a video as animated WebP
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from livepeer_tool_sdk import ToolError, sdk, tool

# Accepted aliases for a tool's primary media input, in preference order.
#
# These handlers used to read one hardcoded key with a bare subscript. A caller
# who sent the URL under an equivalent name got a `KeyError`, which the server's
# catch-all turns into an opaque `HTTP 500 "internal error"` — and which the
# orchestrator then reports as "No orchestrator available", i.e. a capacity
# problem that the client retries forever. `sdk.resolve_media_input` exists for
# exactly this and has been used by tool-yolo since the bug it was written for;
# the ffmpeg family never adopted it.
#
# `source_url` leads because that is what the MCP `run_capability` surface sends
# and what every one of these schemas declares.
_VIDEO_KEYS = ("source_url", "video_url", "url")
_IMAGE_KEYS = ("source_url", "image_url", "url")
_OVERLAY_BASE_KEYS = ("base_url", "source_url", "video_url")
_OVERLAY_ASSET_KEYS = ("overlay_url", "image_url")
_MUX_VIDEO_KEYS = ("video_url", "source_url")
_MUX_AUDIO_KEYS = ("audio_url",)

logger = logging.getLogger(__name__)

_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus")

# ── ffmpeg-concat internals: stream-copy fast path + robust fallback ──
#
# Why: the old cut path ALWAYS re-encoded the whole timeline via a
# filter_complex concat. On the shared 2-vCPU tool VM that runs at
# ~0.37x realtime, so any longer reel blew past the timeout and 502'd —
# AND the filter graph required every clip to carry a same-resolution
# video+audio pair, so an audio-less or odd-sized clip 502'd instantly.
# Now: probe first; if all clips already share a copy-safe profile
# (the common case — clips from one model), concat with `-c copy`
# (seconds, no re-encode). Only heterogeneous inputs are re-encoded,
# and then per-clip-normalized so mixed res / fps / missing-audio no
# longer error.

_CONCAT_TIMEOUT_S = 600.0  # was 300; the ceiling that long reels hit
_CONCAT_MAX_INPUT_BYTES = 2 * 1024**3
_CONCAT_MIN_FREE_BYTES = 1024**3  # Base headroom, plus room for stitched and muxed outputs.
_TARGET_FPS = 24
# Re-encode envelope for the normalize fallback. `ultrafast` (was
# `veryfast`) roughly halves encode wall-clock on this CPU-bound host.
_X264_NORMALIZE = [
    "-c:v", "libx264", "-crf", "20", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
]


def _probe_stream(
    path: Path, *, grid: bool = False, skip_cover_art: bool = False, video_index: int | None = None,
) -> dict:
    """Probe a file's primary video + audio stream via ffprobe.

    Returns the fields that determine concat compatibility plus the
    container duration. Grid probes check for a second image packet and
    select the animation track for AVIF sequences. A probe failure yields an
    all-None profile so the caller falls back to the safe re-encode.
    """
    try:
        # SSRF guard: this probe runs on EVERY ffmpeg-concat input; a crafted
        # playlist input must not let ffprobe follow embedded http/metadata refs.
        packet_probe = ["-read_intervals", "%+#2", "-count_packets"] if grid else []
        proc = subprocess.run(
            ["ffprobe", *sdk.ffprobe_with_protocol_whitelist(
                ["-v", "error", "-print_format", "json",
                 "-show_streams", "-show_format", *packet_probe, str(path)])],
            capture_output=True, text=True, timeout=30, check=False,
        )
        data = json.loads(proc.stdout or "{}")
    except Exception:  # noqa: BLE001 — probe is best-effort
        return {"vcodec": None, "has_audio": False, "duration": 0.0}
    streams = data.get("streams", [])
    if skip_cover_art:
        streams = [s for s in streams if not (s.get("disposition") or {}).get("attached_pic")]
    fmt = data.get("format", {})
    v = next((s for s in streams if s.get("codec_type") == "video"
              and (video_index is None or s.get("index") == video_index)), {})
    tags = fmt.get("tags") or {}
    compatible = tags.get("compatible_brands") or ""
    brands = {tags.get("major_brand")}
    brands.update(compatible[i:i + 4] for i in range(0, len(compatible), 4))
    if grid and video_index is None and "avis" in brands:
        v = next(
            (s for s in streams if s.get("codec_type") == "video"
             and (_int_or_none(s.get("nb_frames")) or 0) > 1),
            v,
        )
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video_frames = _int_or_none(v.get("nb_frames"))
    format_name = fmt.get("format_name", "")
    image_container = (
        format_name.endswith("_pipe") or format_name in ("gif", "ico")
        or not brands.isdisjoint({"avif", "avis", "heic", "heix", "mif1"})
    )
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "vcodec": v.get("codec_name"),
        "format_name": format_name,
        "video_index": v.get("index", "v:0"),
        "is_still": image_container and (video_frames or _int_or_none(v.get("nb_read_packets"))) == 1,
        "width": v.get("width"),
        "height": v.get("height"),
        "sar": v.get("sample_aspect_ratio"),
        "rotation": next(
            (side["rotation"] for side in v.get("side_data_list", []) if "rotation" in side), 0,
        ),
        "pix_fmt": v.get("pix_fmt"),
        "fps": v.get("r_frame_rate"),
        "has_audio": a is not None,
        "acodec": (a or {}).get("codec_name"),
        "sample_rate": (a or {}).get("sample_rate"),
        "channels": (a or {}).get("channels"),
        "duration": duration,
        # The VIDEO stream's own length. The container duration is the longest
        # stream, which is the audio whenever a clip's audio runs long.
        "video_duration": _float_or_none(v.get("duration")),
        "video_frames": video_frames,
        # The AUDIO stream's own length (None without audio).
        "audio_duration": _float_or_none((a or {}).get("duration")),
        # Timeline offsets: a stream that starts after the container's start
        # (a late first frame, or audio that begins before the picture) must be
        # re-aligned, not concatenated as if both began together.
        "avg_fps": v.get("avg_frame_rate"),
        "time_base": v.get("time_base"),
        "video_start": _float_or_zero(v.get("start_time")),
        "audio_start": _float_or_zero((a or {}).get("start_time")),
        "container_start": _float_or_zero(fmt.get("start_time")),
    }


def _float_or_none(x: object) -> float | None:
    try:
        f = float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _float_or_zero(x: object) -> float:
    try:
        return float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _int_or_none(x: object) -> int | None:
    try:
        n = int(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _copy_eligible(profiles: list[dict]) -> bool:
    """True when every clip's VIDEO is stream-copy-safe to concatenate.

    Requires identical video codec / resolution / pix_fmt / fps, only H.264 /
    HEVC (they copy cleanly into MP4), and a plain timeline: constant frame
    rate (a variable-rate clip's frames/fps is not its length, so the demuxer
    would overlap or freeze), and a first frame at the container's start.
    Audio plays no part: it is decoded and re-encoded separately, never copied.
    """
    if not profiles:
        return False
    p0 = profiles[0]
    if p0.get("vcodec") not in ("h264", "hevc"):
        return False
    vk0 = (p0.get("vcodec"), p0.get("width"), p0.get("height"),
           p0.get("pix_fmt"), p0.get("fps"))
    for p in profiles:
        vk = (p.get("vcodec"), p.get("width"), p.get("height"),
              p.get("pix_fmt"), p.get("fps"))
        if vk != vk0:
            return False
        fps = _fps_value(p.get("fps"))
        avg = _fps_value(p.get("avg_fps"))
        if fps and avg and abs(avg - fps) > 0.005 * fps:
            return False  # variable frame rate
        frames, vdur = p.get("video_frames"), p.get("video_duration")
        if fps and frames and vdur and abs(frames / fps - vdur) > 1 / fps:
            return False  # frame count disagrees with the stream's length
        if fps and abs((p.get("video_start") or 0.0) - (p.get("container_start") or 0.0)) > 1 / fps:
            return False  # picture starts late
    return True


def _demux_concat(inputs: list[Path], out: Path, *, copy: bool,
                  durations: list[float] | None = None, video_only: bool = False) -> None:
    """Concat via the demuxer + a list file. ``copy=True`` stream-copies
    (no re-encode). Paths are single-quote-escaped per ffconcat rules.

    ``video_only`` drops audio (``-an``); the cut path joins audio separately.
    ``durations`` pins each file's length on the timeline: without it the
    demuxer uses the container duration, which is the audio's whenever a
    clip's audio outruns its picture, and would push every later clip late."""
    list_file = out.parent / "concat_list.txt"
    lines: list[str] = []
    for i, p in enumerate(inputs):
        lines.append(f"file '{str(p).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'")
        if durations is not None:
            lines.append(f"duration {durations[i]:.6f}")
    list_file.write_text("\n".join(lines) + "\n")
    args = ["-f", "concat", "-safe", "0", "-i", str(list_file)]
    if video_only:
        args += ["-an"]
    if copy:
        args += ["-c", "copy"]
    args += ["-movflags", "+faststart", "-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=_CONCAT_TIMEOUT_S)


def _normalize_clip(src: Path, dst: Path, target_w: int, target_h: int,
                    has_audio: bool, max_seconds: float | None = None,
                    *, with_audio: bool = True) -> None:
    """Re-encode one clip into the canonical concat envelope: target
    WxH (aspect-preserving scale + pad), 24fps, yuv420p, AAC 48k stereo.
    Clips lacking audio get a synthesized silent track so the copy-concat
    that follows sees a uniform stream layout. ``with_audio=False`` emits
    video only (the cut path builds its audio separately)."""
    vf = (f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
          f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black,"
          f"setsar=1,fps={_TARGET_FPS},format=yuv420p")
    # `-t` bounds the encode by construction. A duration read from the file's
    # own header is caller-controlled (a forged mvhd, or a raw stream with no
    # duration at all), so a budget checked against it alone is advisory.
    cap = ["-t", f"{max_seconds:.3f}"] if max_seconds is not None else []
    if not with_audio:
        # Re-zero the timeline: a clip whose picture starts late (its audio is
        # aligned separately) must not carry that offset into the stitch.
        args = ["-i", str(src), "-map", "0:v:0", *cap, "-an", "-vf", f"setpts=PTS-STARTPTS,{vf}",
                *_X264_NORMALIZE,
                "-movflags", "+faststart", "-y", str(dst)]
    elif has_audio:
        args = ["-i", str(src), *cap, "-vf", vf, *_X264_NORMALIZE,
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                "-movflags", "+faststart", "-y", str(dst)]
    else:
        args = ["-i", str(src),
                "-f", "lavfi", "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-map", "0:v:0", "-map", "1:a:0", *cap,
                "-vf", vf, *_X264_NORMALIZE,
                "-c:a", "aac", "-b:a", "192k",
                "-shortest", "-movflags", "+faststart", "-y", str(dst)]
    sdk.run_ffmpeg(args, timeout_s=_CONCAT_TIMEOUT_S)


def _fps_value(raw: object) -> float | None:
    """ffprobe's ``r_frame_rate`` ("30000/1001", "24/1") as a float."""
    try:
        num, _, den = str(raw).partition("/")
        f = float(num) / float(den or 1)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return f if f > 0 else None


def _clip_video_seconds(prof: dict) -> float:
    """A clip's VIDEO length: the video stream's own duration (packet-based, so
    right for variable frame rate too), else frames / fps, else the container
    duration."""
    vdur = prof.get("video_duration")
    if vdur:
        return float(vdur)
    frames, fps = prof.get("video_frames"), _fps_value(prof.get("fps"))
    if frames and fps:
        return frames / fps
    return float(prof.get("duration") or 0.0)


_AUDIO_RATE = 48000


def _audio_segment_filter(i: int, n_samples: int, fade_in_s: float, fade_out_s: float,
                          audio_s: float | None = None, offset_s: float = 0.0) -> str:
    """One clip's audio, cut to exactly ``n_samples`` at 48k stereo.

    ``apad`` + ``atrim`` makes the segment exactly as long as the clip's
    VIDEO (sources run ~30ms short of their picture, which otherwise
    accumulates into audible A/V drift), and the half-sine edge fades take
    the click out of the join. When the real audio ends before the segment
    does (``audio_s`` known and shorter), the fade-out goes at the end of the
    REAL audio, before ``apad``: fading inside the padded silence would leave
    the audio itself stopping with a hard edge."""
    dur = n_samples / _AUDIO_RATE
    # A fade longer than half the clip would overlap its own other edge.
    fade_in_s = min(fade_in_s, dur / 2)
    fade_out_s = min(fade_out_s, dur / 2)
    chain = [
        f"[{i}:a]aresample={_AUDIO_RATE}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        "asetpts=PTS-STARTPTS",
    ]
    if offset_s > 0.001:
        chain += [f"atrim=start={offset_s:.6f}", "asetpts=PTS-STARTPTS"]
        if audio_s is not None:
            audio_s = max(0.0, audio_s - offset_s)
    elif offset_s < -0.001:
        chain.append(f"adelay={round(-offset_s * 1000)}:all=1")
        if audio_s is not None:
            audio_s += -offset_s
    short = audio_s is not None and audio_s < dur - 0.5 / _AUDIO_RATE
    if fade_in_s > 0:
        chain.append(f"afade=t=in:d={fade_in_s:.6f}:curve=hsin")
    if short and fade_out_s > 0:
        fade_out_s = min(fade_out_s, audio_s / 2)
        chain.append(f"afade=t=out:st={audio_s - fade_out_s:.6f}:d={fade_out_s:.6f}:curve=hsin")
    chain += ["apad", f"atrim=end_sample={n_samples}", "asetpts=PTS-STARTPTS"]
    if not short and fade_out_s > 0:
        chain.append(f"afade=t=out:st={dur - fade_out_s:.6f}:d={fade_out_s:.6f}:curve=hsin")
    return ",".join(chain) + f"[s{i}]"


def _cut_audio_filter(durations: list[float], edge_fade_s: float, source_fade_in_s: float,
                      audio_durations: list[float | None] | None = None,
                      offsets: list[float] | None = None) -> str:
    """Audio graph for the cut join: N segments, each exactly its clip's video
    length, concatenated. Segment ends come from CUMULATIVE sample boundaries
    (round(cum_end*48k) - round(cum_start*48k)) so rounding never drifts."""
    parts: list[str] = []
    cum = 0.0
    for i, d in enumerate(durations):
        start = round(cum * _AUDIO_RATE)
        cum += d
        n_samples = max(1, round(cum * _AUDIO_RATE) - start)
        first, last = i == 0, i == len(durations) - 1
        fade_in = source_fade_in_s if first else max(edge_fade_s, source_fade_in_s)
        fade_out = 0.0 if last else edge_fade_s
        audio_s = audio_durations[i] if audio_durations else None
        offset = offsets[i] if offsets else 0.0
        parts.append(_audio_segment_filter(i, n_samples, fade_in, fade_out, audio_s, offset))
    labels = "".join(f"[s{i}]" for i in range(len(durations)))
    parts.append(f"{labels}concat=n={len(durations)}:v=0:a=1[a]")
    return ";".join(parts)


def _audio_offset(prof: dict) -> float:
    """Video start minus audio start (0 for a clip with no audio)."""
    if not prof.get("has_audio"):
        return 0.0
    return (prof.get("video_start") or 0.0) - (prof.get("audio_start") or 0.0)


def _cut_audio(inputs: list[Path], profiles: list[dict], durations: list[float],
               out: Path, edge_fade_s: float, source_fade_in_s: float) -> None:
    """Decode every input's audio (silence for a clip with none), join with
    edge fades, and encode AAC ONCE. Stream-copying AAC across joins loses the
    encoder's 1024-sample priming at each cut, which is the audible pop."""
    args: list[str] = []
    for p, prof in zip(inputs, profiles):
        if prof.get("has_audio"):
            args += ["-i", str(p)]
        else:
            args += ["-f", "lavfi", "-i",
                     f"anullsrc=channel_layout=stereo:sample_rate={_AUDIO_RATE}"]
    args += ["-filter_complex", _cut_audio_filter(durations, edge_fade_s, source_fade_in_s,
                                           [p.get("audio_duration") for p in profiles],
                                           [_audio_offset(p) for p in profiles]),
             "-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=_CONCAT_TIMEOUT_S)


def _concat_cut(inputs: list[Path], out: Path, work_dir: Path,
                edge_fade_ms: int = 8, source_fade_in_ms: int = 0) -> None:
    """Concatenate clips end-to-end (transition='cut').

    Video and audio take separate paths. Video: if all clips already share a
    copy-safe profile, stream-copy them (seconds, no re-encode) and
    sanity-check the output duration; otherwise normalize each clip, then
    copy-concat. Audio (when any clip has some): decoded, cut to each clip's
    video length, edge-faded and encoded once, then muxed with the video.
    """
    profiles = [_probe_stream(p) for p in inputs]
    any_audio = any(p.get("has_audio") for p in profiles)
    # The video is always an intermediate: it is the output only when no clip
    # has audio and the copy path was taken (moved into place below).
    video_out = work_dir / "cut_video.mp4"
    durations = [_clip_video_seconds(p) for p in profiles]
    video_done = False

    if _copy_eligible(profiles) and all(d > 0 for d in durations):
        try:
            _demux_concat(inputs, video_out, copy=True, durations=durations, video_only=True)
            expected = sum(durations)
            actual_prof = _probe_stream(video_out)
            actual = actual_prof.get("video_duration") or actual_prof.get("duration") or 0.0
            # Accept when the stitched video matches what the inputs measure on
            # their own: total length within 5% or 1s, and (a copy drops no
            # frame) the same frame count. A mismatch means the copy produced
            # a broken timeline — fall through to the re-encode instead.
            in_frames = [p.get("video_frames") for p in profiles]
            out_frames = actual_prof.get("video_frames")
            frames_ok = not (all(in_frames) and out_frames) or out_frames == sum(in_frames)
            if frames_ok and (expected <= 0 or abs(actual - expected) <= max(1.0, 0.05 * expected)):
                logger.info(
                    "ffmpeg-concat: stream-copy fast path OK (%.1fs, %d clips)",
                    actual, len(inputs),
                )
                video_done = True
            else:
                logger.warning(
                    "ffmpeg-concat: copy output %.1fs / %s frames != expected %.1fs / %s; re-encoding",
                    actual, out_frames, expected, sum(in_frames) if all(in_frames) else "?",
                )
        except ToolError as e:
            logger.warning("ffmpeg-concat: copy path failed (%s); re-encoding", e)

    used_fallback = not video_done
    if not video_done:
        video_out.unlink(missing_ok=True)  # A rejected stream copy may have left a full intermediate.
        # Heterogeneous inputs (mixed codec / resolution / fps / audio).
        target_w = max((p.get("width") or 0) for p in profiles) or 1280
        target_h = max((p.get("height") or 0) for p in profiles) or 720
        target_w -= target_w % 2  # libx264 needs mod-2 dimensions
        target_h -= target_h % 2
        norm_dir = work_dir / "norm"
        norm_dir.mkdir(parents=True, exist_ok=True)
        logger.info(
            "ffmpeg-concat: re-encode fallback — normalizing %d clips to %dx%d",
            len(inputs), target_w, target_h,
        )
        normalized: list[Path] = []
        for i, (src, prof) in enumerate(zip(inputs, profiles)):
            dst = norm_dir / f"n{i}.mp4"
            _normalize_clip(src, dst, target_w, target_h, bool(prof.get("has_audio")),
                            with_audio=False)
            normalized.append(dst)
        # Normalizing re-times to _TARGET_FPS, so measure the normalized video.
        durations = [_normalized_video_seconds(p) for p in normalized]
        try:
            sdk.require_free_space(work_dir, _CONCAT_MIN_FREE_BYTES + sum(p.stat().st_size for p in normalized))
            _demux_concat(normalized, video_out, copy=True, durations=durations, video_only=True)
        finally:
            shutil.rmtree(norm_dir, ignore_errors=True)

    if not any_audio and not used_fallback:
        # All-silent inputs on the copy path stay a video-only output.
        video_out.replace(out)
        return
    # (On the fallback, all-silent inputs get a silent AAC track, as the
    # per-clip normalize always gave them.)

    audio = work_dir / "cut_audio.m4a"
    _cut_audio(inputs, profiles, durations, audio, edge_fade_ms / 1000.0, source_fade_in_ms / 1000.0)
    sdk.run_ffmpeg(
        ["-i", str(video_out), "-i", str(audio), "-map", "0:v", "-map", "1:a",
         "-c", "copy", "-movflags", "+faststart", "-y", str(out)],
        timeout_s=_CONCAT_TIMEOUT_S,
    )


# LPA-762: the overlap is a whole number of frames. xfade blends whole frames and acrossfade blends an exact time, so the old
# 0.3s (7.2 frames at 24fps) left the sound up to ~17ms off the picture after a join.
_XFADE_S = round(0.3 * _TARGET_FPS) / _TARGET_FPS
# A clip in the middle of the chain is overlapped at BOTH ends, so it must be
# longer than two transitions; the margin keeps xfade from being handed an
# offset at or past the clip's last frame.
_XFADE_MIN_CLIP_S = 0.7
# Resource budget for the transition path. Unlike `cut` (normalizes one clip at
# a time, then stream-copies), xfade opens EVERY normalized input in one ffmpeg
# process, so memory grows with clip count x frame size: measured 3.5 GB peak
# for 30 x 1080p and 4.4 GB for 10 clips with one 4K input — over this
# container's 4 GB limit, where an OOM kill takes every concurrent ffmpeg job
# in the container with it. These caps keep the worst case well inside it.
_XFADE_MAX_CLIPS = 12
_XFADE_MAX_LONG_EDGE = 1920
# Measured on tool-staging-0 (2026-09-25, the deployed image), wall time of the
# tool itself:
#   6 x 15.1s  ( 89s of footage) -> 123s
#   11 x 15.1s (163s)            -> 300.7s  (past the orchestrator's 300s hop)
#   12 x 8.3s  (100s)            -> 124s
#   12 x 7.0s  ( 84s)            -> 171s    (same shape, more load: shared host)
# Work that finishes after its caller gave up is still billed and discarded.
# 90s keeps every measured shape well inside storyboard's 280s transition
# timeout (its cut timeout stays 180s) and the orchestrator's 300s hop, with
# room for the variance this host shows.
_XFADE_MAX_TOTAL_S = 90.0


def _xfade_filter(durations: list[float], transition: str, source_fade_in_ms: int = 0,
                  audio_durations: list[float | None] | None = None,
                  offsets: list[float] | None = None) -> str:
    """The filter graph that chains a 7-frame (~0.29s) transition across N inputs.

    ``durations`` are each input's VIDEO length. xfade's ``offset`` is measured
    on the ACCUMULATED output, not on the clip it is fading from: the k-th join
    starts 0.3s before the end of everything stitched so far, and every join
    shortens that running length by 0.3s. The old 2-clip graph hard-coded
    ``offset=4.7`` — correct only when the first clip happened to be 5s long.

    Inputs 0..N-1 are the normalized, video-only clips; inputs N..2N-1 are the
    SOURCE clips (or silence), which supply the audio. Each clip's audio goes
    through the cut path's own ``_audio_segment_filter``: aligned to its picture
    by ``offsets`` (video start minus audio start), padded or trimmed to exactly
    the clip's video length in samples, then cross-faded. LPA-762: the old graph
    trimmed audio by timestamp before re-zeroing it, so a clip whose audio
    started late lost that much sound at every join (335ms out by the third
    clip), and a clip whose picture started late was shifted by that offset.
    Video inputs are re-timed onto a shared frame rate and timebase, which
    xfade requires.

    ``source_fade_in_ms`` fades each input's audio in (half-sine) before the
    chain, to soften a source's start-of-clip burst.

    Output length = sum(durations) - (N - 1) * _XFADE_S, on both streams.
    """
    kind = "fade" if transition == "crossfade-300" else "fadeblack"
    n = len(durations)
    parts: list[str] = []
    for i, d in enumerate(durations):
        # `fps` last: trim/settb leave the link's frame rate unset, and xfade in
        # ffmpeg 7.x refuses an input with no constant rate ("current rate of
        # 1/0 is invalid") — measured on the production image's own ffmpeg
        # (7.1.5), while 6.1 and 8.0 accepted it. It also gives every input
        # the same 1/24 timebase, which xfade requires.
        parts.append(f"[{i}:v]trim=end={d:.3f},setpts=PTS-STARTPTS,fps={_TARGET_FPS}[v{i}]")
        # Input n+i is clip i's SOURCE audio, aligned to its picture by the cut path's own segment builder.
        parts.append(_audio_segment_filter(n + i, round(d * _AUDIO_RATE), source_fade_in_ms / 1000.0, 0.0,
                                           audio_durations[i] if audio_durations else None,
                                           offsets[i] if offsets else 0.0))
    prev_v, prev_a = "[v0]", f"[s{n}]"
    running = durations[0]
    for k in range(1, n):
        last = k == n - 1
        vout = "[v]" if last else f"[vx{k}]"
        aout = "[a]" if last else f"[ax{k}]"
        offset = running - _XFADE_S
        parts.append(
            f"{prev_v}[v{k}]xfade=transition={kind}:duration={_XFADE_S:.6f}:"
            f"offset={offset:.6f}{vout}"
        )
        parts.append(f"{prev_a}[s{n + k}]acrossfade=d={_XFADE_S:.6f}{aout}")
        prev_v, prev_a = vout, aout
        running = running + durations[k] - _XFADE_S
    return ";".join(parts)


def _xfade_target(profiles: list[dict]) -> tuple[int, int]:
    """The letterbox frame for a transition stitch: the largest width and
    height among the clips, scaled down to _XFADE_MAX_LONG_EDGE, even-sized."""
    w = max((p.get("width") or 0) for p in profiles) or 1280
    h = max((p.get("height") or 0) for p in profiles) or 720
    scale = min(1.0, _XFADE_MAX_LONG_EDGE / max(w, h))
    w, h = int(w * scale), int(h * scale)
    return w - w % 2, h - h % 2


def _normalized_video_seconds(path: Path) -> float:
    """A normalized clip's video length: frames / the normalize frame rate
    (exact, since _normalize_clip forces _TARGET_FPS), else the stream's own
    duration. Never the container duration."""
    prof = _probe_stream(path)
    frames = prof.get("video_frames")
    if frames:
        return frames / _TARGET_FPS
    return float(prof.get("video_duration") or 0.0)


def _concat_xfade(inputs: list[Path], out: Path, work_dir: Path, transition: str,
                  source_fade_in_ms: int = 0) -> None:
    """Stitch N clips with a 7-frame (~0.29s) transition at every join.

    xfade needs every input on the same size, frame rate, pixel format and
    audio layout, so each clip is first normalized into the concat envelope
    (the same one the cut path's fallback uses — mixed aspect is letterboxed,
    and a clip with no audio gets a silent track so acrossfade always has a
    pair to blend). Lengths are measured AFTER normalizing, on the video.
    """
    profiles = [_probe_stream(p) for p in inputs]
    # Budget first, before any encode: the source video lengths are enough to
    # refuse a stitch this host should not attempt.
    total = sum(float(p.get("video_duration") or p.get("duration") or 0.0) for p in profiles)
    if total > _XFADE_MAX_TOTAL_S:
        raise ToolError(
            f"transition '{transition}' stitches up to {_XFADE_MAX_TOTAL_S:.0f}s of clips; "
            f"these total {total:.0f}s. Use transition='cut', or stitch in shorter parts.",
            status=400,
        )
    target_w, target_h = _xfade_target(profiles)
    norm_dir = work_dir / "norm"
    norm_dir.mkdir(parents=True, exist_ok=True)
    normalized: list[Path] = []
    # The metadata check above is a fast refusal, not the bound: each clip's
    # encode is capped at whatever budget is left, so the work stays within
    # _XFADE_MAX_TOTAL_S whatever the headers claim.
    durations: list[float] = []
    for i, (src, prof) in enumerate(zip(inputs, profiles)):
        remaining = _XFADE_MAX_TOTAL_S - sum(durations)
        if remaining < _XFADE_MIN_CLIP_S:
            raise ToolError(
                f"transition '{transition}' stitches up to {_XFADE_MAX_TOTAL_S:.0f}s of clips; "
                f"clips 0-{i - 1} already fill it. Use transition='cut', or stitch in shorter parts.",
                status=400,
            )
        dst = norm_dir / f"x{i}.mp4"
        _normalize_clip(src, dst, target_w, target_h, bool(prof.get("has_audio")), max_seconds=remaining,
                        with_audio=False)
        normalized.append(dst)
        durations.append(_normalized_video_seconds(dst))

    too_short = [i for i, d in enumerate(durations) if d < _XFADE_MIN_CLIP_S]
    if too_short:
        raise ToolError(
            f"transition '{transition}' needs every clip to be at least "
            f"{_XFADE_MIN_CLIP_S}s long; clip(s) {too_short} are "
            f"{[round(durations[i], 2) for i in too_short]}s. "
            "Use transition='cut' for very short clips.",
            status=400,
        )

    logger.info(
        "ffmpeg-concat: xfade %s across %d clips at %dx%d (durations %s)",
        transition, len(normalized), target_w, target_h,
        [round(d, 2) for d in durations],
    )
    args: list[str] = []
    for p in normalized:
        args.extend(["-i", str(p)])
    for src, prof in zip(inputs, profiles):
        if prof.get("has_audio"):
            args.extend(["-i", str(src)])
        else:
            args.extend(["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={_AUDIO_RATE}"])
    args += [
        "-filter_complex", _xfade_filter(durations, transition, source_fade_in_ms,
                                         [p.get("audio_duration") for p in profiles],
                                         [_audio_offset(p) for p in profiles]),
        "-map", "[v]", "-map", "[a]",
        *_X264_AAC_MP4,
        "-y", str(out),
    ]
    sdk.run_ffmpeg(args, timeout_s=_CONCAT_TIMEOUT_S)


def _is_audio_url(url: str) -> bool:
    """Heuristic: does the URL path end in an audio extension?"""
    path = url.split("?", 1)[0].split("#", 1)[0].lower()
    return path.endswith(_AUDIO_EXTS)


def _ffmpeg_stderr(args: list[str], *, timeout_s: float = 300.0) -> str:
    """Run ffmpeg and return its stderr text even on success.

    sdk.run_ffmpeg only exposes stderr on a non-zero exit; some tools (e.g.
    silencedetect) emit their result to stderr on a *successful* run. This
    local helper captures it without changing the shared SDK contract.
    """
    import subprocess

    try:
        # Same protocol restriction as sdk.run_ffmpeg — this analysis pass also
        # decodes the fetched (attacker-controlled) input.
        proc = subprocess.run(
            ["ffmpeg", *sdk.with_protocol_whitelist(args)],
            capture_output=True,
            timeout=timeout_s,
            check=False,
            text=True,
        )
    except subprocess.TimeoutExpired as e:
        raise ToolError(f"ffmpeg timed out after {timeout_s}s", status=502) from e
    except FileNotFoundError as e:
        raise ToolError("ffmpeg not installed in container", status=500) from e
    # silencedetect + "-f null -" exits 0; a real failure still raises.
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-12:]
        raise ToolError(
            f"ffmpeg exited {proc.returncode}: {chr(10).join(tail) or '(no stderr)'}",
            status=502,
        )
    return proc.stderr or ""


def _fade_ms_param(params: dict, key: str, default: int) -> int:
    """Check a 0–500 ms fade for direct calls to ffmpeg_concat."""
    value = params.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 500:
        raise ToolError(f"param '{key}' must be an integer from 0 to 500; got {value!r}", status=400)
    return value


@tool(
    "ffmpeg-concat",
    schema={
        "clips": {
            "type": "array",
            "items": "url",
            "min": 1,
            "max": 30,
        },
        "transition": {
            "type": "string",
            "enum": ["cut", "crossfade-300", "fade-black"],
            "default": "cut",
        },
        "audio_edge_fade_ms": {"type": "integer", "min": 0, "max": 500, "default": 8},
        "audio_source_fade_in_ms": {"type": "integer", "min": 0, "max": 500, "default": 0},
    },
    description=(
        "Stitch 1-30 clips into a single MP4. Transitions: cut "
        "(no overlap), crossfade-300 (300ms crossfade between every "
        "adjacent pair), fade-black (300ms fade through black between "
        "every adjacent pair). A transition shortens the reel by 0.3s "
        "per join; it takes up to 12 clips and 90s in total, each at "
        "least 0.7s, output at most 1920px on the long edge. Audio: on cut, "
        "audio is re-encoded once and cut to each clip's video length, with "
        "an audio_edge_fade_ms (default 8) half-sine fade at every join; "
        "audio_source_fade_in_ms (default 0) fades in the start of every "
        "clip, to soften a source's opening burst. A single clip with "
        "transition=cut re-times its audio and applies audio_source_fade_in_ms; "
        "the transitions need at least 2 clips."
    ),
)
def ffmpeg_concat(
    params: dict,
    work_dir: Path,
    auth: dict,
) -> dict:
    """Stitch input clips into ``work_dir/out.mp4``.

    Parameters
    ----------
    params
        ``clips`` (required): list of 1-30 https URLs (transitions need 2+).
        ``transition`` (optional): one of cut / crossfade-300 / fade-black.
        ``audio_edge_fade_ms`` (optional, 0-500, default 8): audio fade at
        each internal cut join.
        ``audio_source_fade_in_ms`` (optional, 0-500, default 0): audio
        fade-in at the start of every input clip.
    work_dir
        Per-call directory the adapter created.
    auth
        Forwarded auth metadata (bearer in ``auth.bearer`` if the
        capability is configured ``requires_auth: true``). Not used
        by this tool because input URLs come from upstream creative
        pipelines and are public fal.media / GCS URLs.
    """
    clips: list[str] = params["clips"]
    transition: str = params.get("transition", "cut")
    edge_fade_ms = _fade_ms_param(params, "audio_edge_fade_ms", 8)
    source_fade_in_ms = _fade_ms_param(params, "audio_source_fade_in_ms", 0)

    if transition != "cut" and len(clips) < 2:
        raise ToolError(
            f"transition '{transition}' joins clips and needs at least 2; got {len(clips)}. "
            "Use transition='cut' for a single clip.",
            status=400,
        )
    if transition != "cut" and len(clips) > _XFADE_MAX_CLIPS:
        # Refused before anything is downloaded or encoded — see _XFADE_MAX_CLIPS.
        raise ToolError(
            f"transition '{transition}' stitches up to {_XFADE_MAX_CLIPS} clips at once; "
            f"got {len(clips)}. Use transition='cut', or stitch in parts of "
            f"{_XFADE_MAX_CLIPS} and join those.",
            status=400,
        )

    logger.info(
        "ffmpeg-concat: clips=%d transition=%s work_dir=%s",
        len(clips),
        transition,
        work_dir,
    )

    out = work_dir / "out.mp4"
    rendering = False
    try:
        inputs = sdk.fetch_inputs(clips, work_dir, max_total_bytes=_CONCAT_MAX_INPUT_BYTES,
                                  min_free_bytes=_CONCAT_MIN_FREE_BYTES)
        sdk.require_free_space(work_dir, _CONCAT_MIN_FREE_BYTES + 2 * sum(p.stat().st_size for p in inputs))
        rendering = True
        if transition == "cut":
            # Smart path: stream-copy when compatible, else normalize +
            # copy-concat. See _concat_cut for the full rationale.
            _concat_cut(inputs, out, work_dir, edge_fade_ms, source_fade_in_ms)
        else:
            # crossfade-300 / fade-black across N clips — must re-encode.
            _concat_xfade(inputs, out, work_dir, transition, source_fade_in_ms)
    except ToolError as e:
        # B: make failures diagnosable. The framework swallows the
        # ToolError body without logging it, which is why concat 502s
        # went uninvestigated. Log the real reason (status + message)
        # before re-raising it unchanged to the caller.
        logger.error(
            "ffmpeg-concat FAILED (status=%s, clips=%d, transition=%s): %s",
            e.status, len(clips), transition, e if rendering else "input staging failed",
        )
        raise
    finally:
        shutil.rmtree(work_dir / "inputs", ignore_errors=True)

    if not out.exists() or out.stat().st_size < 1024:
        raise ToolError(
            "ffmpeg-concat completed but output is missing or too small "
            f"({out.stat().st_size if out.exists() else 0} bytes). "
            "Likely cause: input clips are corrupted or have incompatible streams.",
            status=502,
        )

    return {
        "output": "out.mp4",
        "metadata": {
            "format": "mp4",
            "clip_count": len(clips),
            "transition": transition,
            "size_bytes": out.stat().st_size,
        },
    }


# ── A2 tools ───────────────────────────────────────────────────────


_X264_AAC_MP4 = [
    "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
    "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-b:a", "192k",
    "-movflags", "+faststart",
]


def _output_metadata(out: Path, **extra: object) -> dict:
    return {"size_bytes": out.stat().st_size, **extra}


def _require_output(out: Path, cap_name: str, *, min_bytes: int = 1024) -> None:
    if not out.exists() or out.stat().st_size < min_bytes:
        raise ToolError(
            f"{cap_name} completed but output is missing or too small "
            f"({out.stat().st_size if out.exists() else 0} bytes)",
            status=502,
        )


# ffprobe prints the container duration to microseconds, so "reaches the end" allows
# one millisecond of rounding, not a frame: a window that stops a frame early still cuts.
_TRIM_WHOLE_TOLERANCE_S = 0.001
# Codecs the re-encode path itself produces: a remux of these keeps the output contract.
_REMUX_VIDEO_CODECS = ("h264",)
_REMUX_AUDIO_CODECS = ("aac",)


def _trim_covers_whole_source(start: float, window_end: float, inp: Path) -> bool:
    """True when [start, window_end) keeps the entire source and the source is already
    an h264 (yuv420p) / aac-or-silent stream, so a stream copy is equivalent to the
    re-encode. Any probe failure answers False: the frame-accurate re-encode is the
    safe default."""
    if start > _TRIM_WHOLE_TOLERANCE_S:
        return False
    prof = _probe_stream(inp)
    duration = prof.get("duration") or 0.0
    if duration <= 0 or window_end + _TRIM_WHOLE_TOLERANCE_S < duration:
        return False
    if prof.get("vcodec") not in _REMUX_VIDEO_CODECS or prof.get("pix_fmt") != "yuv420p":
        return False
    return not prof.get("has_audio") or prof.get("acodec") in _REMUX_AUDIO_CODECS


def _remux_mp4(inp: Path, out: Path) -> bool:
    """Stream-copy the first video and audio stream into a faststart mp4. False (and
    no output left behind) when ffmpeg refuses, so the caller re-encodes instead."""
    try:
        sdk.run_ffmpeg(
            ["-i", str(inp), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
             "-dn", "-sn", "-movflags", "+faststart", "-y", str(out)],
            timeout_s=120.0,
        )
        _require_output(out, "ffmpeg-trim")
    except ToolError as e:
        logger.warning("ffmpeg-trim stream copy failed, re-encoding: %s", e)
        out.unlink(missing_ok=True)
        return False
    return True


@tool(
    "ffmpeg-trim",
    media_inputs=(_VIDEO_KEYS,),
    exactly_one=("end_sec", "duration_sec"),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "start_sec": {"type": "number", "min": 0.0},
        "end_sec": {"type": "number", "min": 0.0, "optional": True},
        "duration_sec": {"type": "number", "min": 0.05, "optional": True},
    },
    description=(
        "Trim a clip to a [start_sec, end_sec) window or to "
        "duration_sec starting at start_sec. Supply exactly one of "
        "end_sec / duration_sec."
    ),
)
def ffmpeg_trim(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    start = float(params.get("start_sec", 0.0))
    end = params.get("end_sec")
    dur = params.get("duration_sec")
    if (end is None) == (dur is None):
        raise ToolError(
            "ffmpeg-trim requires exactly one of end_sec or duration_sec",
            status=400,
        )
    if end is not None and float(end) <= start:
        raise ToolError(
            f"end_sec ({end}) must be greater than start_sec ({start})",
            status=400,
        )
    window_end = float(end) if end is not None else start + float(dur)
    if not math.isfinite(window_end):
        raise ToolError("trim window end must be finite", status=400)
    [inp] = sdk.fetch_inputs([src], work_dir)
    out = work_dir / "out.mp4"
    if _trim_covers_whole_source(start, window_end, inp) and _remux_mp4(inp, out):
        # LPA-341: a window that keeps the whole clip needs no frame-accurate cut, so the
        # (minutes-long, at 1080p) libx264 pass is skipped. The output contract holds:
        # an h264/aac mp4, because only such sources are remuxed.
        return {
            "output": "out.mp4",
            "metadata": _output_metadata(
                out, format="mp4", start_sec=start,
                end_sec=end, duration_sec=dur, trim_mode="copy",
            ),
        }
    args = ["-ss", f"{start:.3f}", "-i", str(inp)]
    if end is not None:
        args += ["-to", f"{float(end) - start:.3f}"]
    else:
        args += ["-t", f"{float(dur):.3f}"]
    args += _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-trim")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", start_sec=start,
            end_sec=end, duration_sec=dur,
        ),
    }


# ── ffmpeg-colorgrade (RC-4) — the missing colour-grade tool cap ──────────
# eq is in ffmpeg's LGPL build (no GPL filter needed). Presets are eq combos;
# explicit params override the preset. Kept intentionally small (brightness /
# contrast / saturation / gamma) — a LUT path can be added later if needed.
_COLORGRADE_PRESETS: dict[str, dict] = {
    "warm":      {"brightness": 0.03, "contrast": 1.08, "saturation": 1.15, "gamma": 1.00},
    "cool":      {"brightness": 0.00, "contrast": 1.05, "saturation": 1.05, "gamma": 1.02},
    "cinematic": {"brightness": -0.02, "contrast": 1.18, "saturation": 0.92, "gamma": 0.95},
    "vibrant":   {"brightness": 0.02, "contrast": 1.10, "saturation": 1.40, "gamma": 1.00},
    "bw":        {"brightness": 0.00, "contrast": 1.10, "saturation": 0.00, "gamma": 1.00},
}


def _build_colorgrade_filter(
    brightness: float, contrast: float, saturation: float, gamma: float
) -> str:
    """Build the ffmpeg `eq` colour-grade filter string."""
    return (
        f"eq=brightness={brightness}:contrast={contrast}"
        f":saturation={saturation}:gamma={gamma}"
    )


@tool(
    "ffmpeg-colorgrade",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "preset": {
            "type": "string",
            "enum": list(_COLORGRADE_PRESETS.keys()),
            "optional": True,
        },
        "brightness": {"type": "number", "min": -1.0, "max": 1.0, "optional": True},
        "contrast": {"type": "number", "min": 0.0, "max": 3.0, "optional": True},
        "saturation": {"type": "number", "min": 0.0, "max": 3.0, "optional": True},
        "gamma": {"type": "number", "min": 0.1, "max": 10.0, "optional": True},
    },
    description=(
        "Colour-grade a video: apply a named preset (warm / cool / cinematic / "
        "vibrant / bw) and/or explicit brightness (-1..1), contrast (0..3), "
        "saturation (0..3), gamma (0.1..10). Explicit values override the preset. "
        "The finishing colour-grade the tool caps were missing."
    ),
)
def ffmpeg_colorgrade(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    preset = params.get("preset")
    grade = {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "gamma": 1.0}
    if preset is not None:
        if preset not in _COLORGRADE_PRESETS:
            raise ToolError(
                f"unknown preset {preset!r}; must be one of "
                f"{list(_COLORGRADE_PRESETS.keys())}",
                status=400,
            )
        grade.update(_COLORGRADE_PRESETS[preset])
    for key in ("brightness", "contrast", "saturation", "gamma"):
        if params.get(key) is not None:
            grade[key] = float(params[key])
    [inp] = sdk.fetch_inputs([src], work_dir)
    out = work_dir / "out.mp4"
    vf = _build_colorgrade_filter(**grade)
    args = ["-i", str(inp), "-vf", vf] + _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-colorgrade")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(out, format="mp4", preset=preset, **grade),
    }


_MAX_RENDER_PIXEL_FRAMES = 3840 * 2160 * 30 * 30


@tool(
    "ffmpeg-kenburns",
    media_inputs=(_IMAGE_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "duration_sec": {"type": "number", "min": 1.0, "max": 30.0, "default": 5.0},
        "direction": {
            "type": "string",
            "enum": ["in", "out", "left", "right"],
            "default": "in",
        },
        "width": {"type": "integer", "min": 320, "max": 3840, "default": 1280},
        "height": {"type": "integer", "min": 320, "max": 3840, "default": 720},
        "fps": {"type": "integer", "min": 12, "max": 60, "default": 30},
    },
    description=(
        "Ken Burns: turn a still image into a slow pan/zoom video clip. "
        "direction in=push-in, out=pull-back, left/right=pan. Deterministic "
        "(ffmpeg zoompan) — the cheap alternative to animating a still via i2v."
    ),
)
def ffmpeg_kenburns(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_IMAGE_KEYS, label="an image URL"
    )
    dur = float(params.get("duration_sec", 5.0))
    direction = params.get("direction", "in")
    w = int(params.get("width", 1280))
    h = int(params.get("height", 720))
    fps = int(params.get("fps", 30))
    total = max(2, int(round(dur * fps)))
    if w % 2 or h % 2:
        raise ToolError("Ken Burns width and height must be even", status=400)
    if w * h * total > _MAX_RENDER_PIXEL_FRAMES:
        raise ToolError(
            "Ken Burns render is too large. Reduce width, height, duration or fps.",
            status=400,
        )
    size = f"{w}x{h}"

    # Pre-scale up so zoompan sub-pixel steps stay smooth (avoids jitter),
    # then apply the motion. zoompan `d` is the total output frame count.
    prescale = f"scale={w * 4}:-1"
    if direction == "in":
        z = f"min(zoom+{0.5 / total:.6f},1.5)"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif direction == "out":
        # start zoomed-in (1.5) on the first frame, ease back to 1.0
        z = f"if(eq(on,0),1.5,max(zoom-{0.5 / total:.6f},1.0))"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif direction == "left":
        z = "1.25"
        x, y = f"(iw-iw/zoom)*(1-on/{total})", "ih/2-(ih/zoom/2)"
    else:  # right
        z = "1.25"
        x, y = f"(iw-iw/zoom)*(on/{total})", "ih/2-(ih/zoom/2)"

    vf = (
        f"{prescale},zoompan=z='{z}':d={total}:x='{x}':y='{y}':"
        f"s={size}:fps={fps},format=yuv420p"
    )
    [inp] = sdk.fetch_inputs([src], work_dir)
    out = work_dir / "out.mp4"
    args = ["-loop", "1", "-i", str(inp), "-frames:v", str(total), "-vf", vf]
    args += _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-kenburns")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", duration_sec=dur, direction=direction, size=size,
        ),
    }


@tool(
    "ffmpeg-denoise",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "strength": {"type": "number", "min": 0.0, "max": 97.0, "default": 12.0},
    },
    description=(
        "Clean the audio track of a video (or an audio file): FFT denoise "
        "(afftdn) to strip hiss/hum/background. Video stream is copied "
        "untouched; only audio is re-encoded."
    ),
)
def ffmpeg_denoise(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    strength = float(params.get("strength", 12.0))
    audio_filter = f"afftdn=nr={max(0.01, strength)}" if strength else "anull"
    [inp] = sdk.fetch_inputs([src], work_dir)
    is_audio = _is_audio_url(src)
    if is_audio:
        out = work_dir / "out.m4a"
        args = ["-i", str(inp), "-af", audio_filter,
                "-c:a", "aac", "-b:a", "192k", "-y", str(out)]
    else:
        out = work_dir / "out.mp4"
        args = ["-i", str(inp), "-af", audio_filter,
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-denoise")
    return {
        "output": out.name,
        "metadata": _output_metadata(
            out, format="m4a" if is_audio else "mp4", strength=strength,
        ),
    }


@tool(
    "ffmpeg-stabilize",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "smoothing": {"type": "integer", "min": 1, "max": 100, "default": 15},
    },
    description=(
        "Stabilize shaky footage with a 2-pass vidstab (detect + transform). "
        "Requires an ffmpeg built with libvidstab. smoothing = camera-path "
        "window in frames (higher = smoother/more crop)."
    ),
)
def ffmpeg_stabilize(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    smoothing = int(params.get("smoothing", 15))
    [inp] = sdk.fetch_inputs([src], work_dir)
    trf = work_dir / "transforms.trf"
    # Pass 1 — analyze camera motion into a transforms file.
    sdk.run_ffmpeg(
        ["-i", str(inp), "-vf", f"vidstabdetect=shakiness=8:result={trf}",
         "-f", "null", "-"],
        timeout_s=300.0,
    )
    out = work_dir / "out.mp4"
    # Pass 2 — apply the smoothed transform + gentle unsharp.
    args = ["-i", str(inp), "-vf",
            f"vidstabtransform=input={trf}:smoothing={smoothing}:crop=black,"
            "unsharp=5:5:0.8:3:3:0.4"]
    args += _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=600.0)
    _require_output(out, "ffmpeg-stabilize")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(out, format="mp4", smoothing=smoothing),
    }


_REFRAME_PRESETS = ("9:16", "16:9", "1:1", "4:5", "4:3", "3:4", "2:3")
_REFRAME_ASPECT_PATTERN = r"^[1-9][0-9]{0,8}:[1-9][0-9]{0,8}$"
_DISCARD_COVER_ART = ["-discard:v", "all", "-discard:V", "none"]
_X264_MAX_DIMENSION = 16384
_REFRAME_DIMENSION = {
    "type": "integer", "optional": True, "min": 2, "max": _X264_MAX_DIMENSION,
    "multipleOf": 2,
    "description": "Exact crop size in pixels. Send width and height together instead of aspect.",
}


def _reframe_crop_geometry(
    inp: Path, ratio: tuple[int, int], size: tuple[int, int] | None,
) -> tuple[int, int]:
    # Read one decoded frame using the same automatic video selection and
    # autorotation as the render. Stream headers can miss frame-level rotation.
    args = ["-v", "error", "-abort_on", "empty_output", *_DISCARD_COVER_ART,
            "-i", str(inp), "-an", "-sn", "-dn",
            "-frames:v", "1", "-c:v", "wrapped_avframe", "-f", "framecrc", "-"]
    try:
        probe = subprocess.run(
            ["ffmpeg", *sdk.with_protocol_whitelist(args)],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise ToolError("timed out reading a source video frame", status=502) from e
    dims = re.search(r"^#dimensions 0: ([0-9]+)x([0-9]+)$", probe.stdout, re.MULTILINE)
    if probe.returncode or not dims:
        raise ToolError("could not read a video frame from the source", status=400)
    iw, ih = map(int, dims.groups())
    if size:
        w, h = size
        if w > iw or h > ih:
            raise ToolError(f"crop {w}x{h} exceeds the source frame {iw}x{ih}", status=400)
    else:
        aw, ah = ratio
        sar = re.search(r"^#sar 0: ([0-9]+/[0-9]+)$", probe.stdout, re.MULTILINE)
        sn, sd = (_ratio(sar[1]) if sar else None) or (1, 1)
        aw, ah = aw * sd, ah * sn
        w = min(iw, ih * aw // ah) // 2 * 2
        h = min(ih, iw * ah // aw) // 2 * 2
        if not (2 <= w <= _X264_MAX_DIMENSION and 2 <= h <= _X264_MAX_DIMENSION):
            raise ToolError(
                f"aspect produces a {w}x{h} crop from the {iw}x{ih} source. "
                f"H.264 crop dimensions must be even and between 2 and {_X264_MAX_DIMENSION}.",
                status=400,
            )
    return w, h


def _validate_reframe_params(params: dict) -> None:
    aspect = params.get("aspect", "9:16")
    bias = params.get("bias", "top")
    fill = params.get("fill", "crop")
    if fill not in ("crop", "pad", "blur"):
        raise ToolError(
            f"param 'fill' must be one of ['crop', 'pad', 'blur']; got {fill!r}",
            status=400,
        )
    if not isinstance(aspect, str) or not re.fullmatch(_REFRAME_ASPECT_PATTERN, aspect):
        raise ToolError("param 'aspect' must be a positive integer W:H ratio, such as 7:5", status=400)
    if bias not in ("center", "top", "bottom", "left", "right"):
        raise ToolError("param 'bias' must be center, top, bottom, left, or right", status=400)
    if "width" in params or "height" in params:
        if fill != "crop" or "aspect" in params:
            raise ToolError("use 'width' and 'height' with crop fill instead of 'aspect'", status=400)
        width, height = params.get("width"), params.get("height")
        if width is None or height is None:
            raise ToolError("send both 'width' and 'height' for an exact crop", status=400)
        if not all(type(n) is int and 2 <= n <= _X264_MAX_DIMENSION and n % 2 == 0
                   for n in (width, height)):
            raise ToolError(
                f"'width' and 'height' must be even integers between 2 and {_X264_MAX_DIMENSION}",
                status=400,
            )
    if aspect not in _REFRAME_PRESETS and fill != "crop":
        raise ToolError("custom 'aspect' ratios require crop fill", status=400)


@tool(
    "ffmpeg-reframe",
    media_inputs=(_VIDEO_KEYS,),
    validate_params=_validate_reframe_params,
    all_of=(
        {
            "if": {"anyOf": [{"required": ["width"]}, {"required": ["height"]}]},
            "then": {
                "required": ["width", "height"], "not": {"required": ["aspect"]},
                "properties": {"fill": {"const": "crop"}},
            },
        },
        {
            "if": {"required": ["fill"], "properties": {"fill": {"enum": ["pad", "blur"]}}},
            "then": {"properties": {"aspect": {"enum": list(_REFRAME_PRESETS)}}},
        },
    ),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "aspect": {
            "type": "string",
            "pattern": _REFRAME_ASPECT_PATTERN,
            "default": "9:16",
            "description": (
                "W:H ratio with 1–9 digits per positive integer. Custom crops use the display ratio and round down to even pixels. "
                "Pad and blur support 9:16, 16:9, 1:1, 4:5, 4:3, 3:4, and 2:3."
            ),
        },
        "width": _REFRAME_DIMENSION,
        "height": _REFRAME_DIMENSION,
        "bias": {
            "type": "string",
            "enum": ["center", "top", "bottom", "left", "right"],
            "default": "top",
        },
        "fill": {
            "type": "string",
            "enum": ["crop", "pad", "blur"],
            "default": "crop",
        },
    },
    description=(
        "Reframe a video to a target aspect ratio. Crop supports a custom W:H ratio "
        "or an exact width and height within the source frame. fill chooses how: 'crop' "
        "(default) cuts the frame to the target, losing the edges; "
        "'pad' keeps the whole frame and adds black bars; 'blur' keeps the "
        "whole frame over a blurred, enlarged copy of itself. bias picks "
        "which part to keep and applies to crop only — 'top' keeps faces in "
        "frame for talking-head → vertical; pad and blur are centered. "
        "Heuristic; subject-tracked reframe (YOLO) is a follow-up."
    ),
)
def ffmpeg_reframe(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    _validate_reframe_params(params)
    aspect = params.get("aspect", "9:16")
    bias = params.get("bias", "top")
    fill = params.get("fill", "crop")
    aw, ah = (int(part) for part in aspect.split(":"))
    size = (params["width"], params["height"]) if "width" in params else None
    custom = aspect not in _REFRAME_PRESETS
    [inp] = sdk.fetch_inputs([src], work_dir)
    out = work_dir / "out.mp4"
    # Commas inside min()/max() MUST be escaped (\\,) or ffmpeg reads them as
    # filter-chain separators. Force even dims so x264/yuv420p accepts them.
    # `crop` cuts to the largest rectangle of the target ratio that fits, then
    # positions it by `bias`; x/y reference the crop output dims via ow/oh.
    if fill == "crop":
        x = {"left": "0", "right": "iw-ow", "center": "(iw-ow)/2",
             "top": "(iw-ow)/2", "bottom": "(iw-ow)/2"}[bias]
        y = {"top": "0", "bottom": "ih-oh", "center": "(ih-oh)/2",
             "left": "(ih-oh)/2", "right": "(ih-oh)/2"}[bias]
        input_args = ["-i", str(inp)]
        if custom or size:
            cw, ch = _reframe_crop_geometry(inp, (aw, ah), size)
            crop = f"crop={cw}:{ch}:{x}:{y}:exact=1"
            input_args = _DISCARD_COVER_ART + input_args
            if size:
                aspect = f"{cw}:{ch}"
        else:
            cw = f"trunc(min(iw\\,ih*{aw}/{ah})/2)*2"
            ch = f"trunc(min(ih\\,iw*{ah}/{aw})/2)*2"
            crop = f"crop={cw}:{ch}:{x}:{y}"
        args = [*input_args, "-vf", crop]
    else:
        # pad/blur keep the whole frame on a canvas of the target ratio that
        # is never smaller than the source: one side keeps the source's size,
        # the other grows (widening: height = ih; narrowing: width = iw).
        # Computed from iw/ih, so no probe is needed.
        pw = f"round(max(iw\\,ih*{aw}/{ah})/2)*2"
        ph = f"round(max(ih\\,iw*{ah}/{aw})/2)*2"
        if fill == "pad":
            # The source already fits inside the canvas at native size, so
            # "scale to fit" is the identity; centre it on black.
            args = ["-i", str(inp), "-vf",
                    f"pad={pw}:{ph}:(ow-iw)/2:(oh-ih)/2:black"]
        else:
            # Canvas: the source padded to the exact target size (an exact
            # base, so rounding in a crop can never leave the frame 1-2 px
            # short). Background: the source scaled to COVER the canvas then
            # blurred; overlaying it centered on the canvas clips the excess.
            # Foreground: the source at native size (it already fits),
            # overlaid centered.
            ctr = "(main_w-overlay_w)/2:(main_h-overlay_h)/2"
            graph = (
                "[0:v]split=3[c][b][f];"
                f"[c]pad={pw}:{ph}:(ow-iw)/2:(oh-ih)/2:black[canvas];"
                f"[b]scale={pw}:{ph}:force_original_aspect_ratio=increase,"
                "boxblur=20:2[bgb];"
                f"[canvas][bgb]overlay={ctr}[t];"
                f"[t][f]overlay={ctr}[v]"
            )
            args = ["-i", str(inp), "-filter_complex", graph,
                    "-map", "[v]", "-map", "0:a?"]
    args += _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-reframe")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", aspect=aspect, bias=bias, fill=fill
        ),
    }


# ── ffmpeg-last-frame ────────────────────────────────────────────────────────
#
# The still that seeds a same-model continuation when the source model has no
# native extend route (LPA-436). LPA-505 is what happened without it: the
# planner re-animated the ORIGINAL still and the join jumped pose.
#
#   - The TRUE final frame. A seek to `duration - 1/fps` lands on the
#     second-to-last frame whenever the container duration is rounded. Here the
#     last stretch is decoded and `-update 1` keeps overwriting one file, so
#     what is on disk is the frame the decoder emitted LAST.
#   - Full resolution. An image-to-video model seeded with a downscaled frame
#     renders a soft first frame, which is its own visible seam.
#   - Square pixels. A 720x480 anamorphic frame read as 3:2 would continue a
#     squashed picture, so it is scaled to its display aspect.

# Seconds decoded from the end: past the last keyframe of any sane GOP, and
# well inside one call.
_LAST_FRAME_WINDOW_S = 3.0


def _probe_real_video(path: Path) -> dict:
    """The first real video stream and the container duration (cover art is not video)."""
    try:
        proc = subprocess.run(
            ["ffprobe", *sdk.ffprobe_with_protocol_whitelist(
                ["-v", "error", "-print_format", "json",
                 "-show_streams", "-show_format", str(path)])],
            capture_output=True, text=True, timeout=30, check=False,
        )
        data = json.loads(proc.stdout or "{}")
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        raise ToolError("ffprobe could not read the source", status=400) from e
    video = next(
        (s for s in data.get("streams", [])
         if s.get("codec_type") == "video"
         and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    if video is None:
        raise ToolError("the source has no video stream", status=400)
    duration = (_float_or_none(video.get("duration"))
                or _float_or_none((data.get("format") or {}).get("duration")) or 0.0)
    return {"video": video, "duration": duration}


def _ratio(raw: object) -> tuple[int, int] | None:
    """ffprobe's "32:27" or "30000/1001" as a positive (num, den), else None."""
    text = str(raw or "").replace(":", "/")
    num, _, den = text.partition("/")
    try:
        n, d = int(num), int(den or 1)
    except ValueError:
        return None
    return (n, d) if n > 0 and d > 0 else None


@tool(
    "ffmpeg-last-frame",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
    },
    description=(
        "The final frame of a video as a full-resolution PNG with square "
        "pixels. Use it as the start image to continue a clip on the same "
        "model when that model has no native extend route."
    ),
)
def ffmpeg_last_frame(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(params, keys=_VIDEO_KEYS, label="a video URL")
    [inp] = sdk.fetch_inputs([src], work_dir)
    probe = _probe_real_video(inp)
    video, duration = probe["video"], probe["duration"]
    width, height = _int_or_none(video.get("width")), _int_or_none(video.get("height"))
    if not width or not height:
        raise ToolError("the source video has no dimensions", status=400)
    sar = _ratio(video.get("sample_aspect_ratio")) or (1, 1)
    vf = "setsar=1" if sar[0] == sar[1] else "scale=trunc(iw*sar/2)*2:ih,setsar=1"
    window = min(_LAST_FRAME_WINDOW_S, duration) if duration > 0 else _LAST_FRAME_WINDOW_S
    out = work_dir / "last-frame.png"
    sdk.run_ffmpeg(
        ["-sseof", f"-{window:.3f}", "-i", str(inp), "-map", f"0:{video.get('index', 0)}",
         "-vf", vf, "-pix_fmt", "rgb24", "-f", "image2", "-update", "1",
         "-y", str(out)],
        timeout_s=120.0,
    )
    _require_output(out, "ffmpeg-last-frame", min_bytes=64)
    got = _probe_real_video(out)["video"]
    fps = _ratio(video.get("avg_frame_rate"))
    return {
        "output": out.name,
        "metadata": _output_metadata(
            out,
            format="png",
            width=_int_or_none(got.get("width")),
            height=_int_or_none(got.get("height")),
            source_width=width,
            source_height=height,
            source_duration=duration or None,
            source_fps=round(fps[0] / fps[1], 3) if fps else None,
        ),
    }


@tool(
    "ffmpeg-silence-cut",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "threshold_db": {"type": "number", "min": -80.0, "max": -10.0, "default": -35.0},
        "min_silence_sec": {"type": "number", "min": 0.1, "max": 10.0, "default": 0.6},
        "pad_sec": {"type": "number", "min": 0.0, "max": 2.0, "default": 0.1},
        "scope": {"type": "string", "enum": ["edges", "all"], "default": "edges"},
    },
    description=(
        "Remove dead air by silence detection. scope='edges' (default) trims "
        "only the head+tail to the first→last speech. scope='all' also removes "
        "INTERNAL pauses — keeps every speech span (+pad) and re-stitches them, "
        "tightening the pacing of talking-head / podcast footage."
    ),
)
def ffmpeg_silence_cut(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    thr = float(params.get("threshold_db", -35.0))
    min_sil = float(params.get("min_silence_sec", 0.6))
    pad = float(params.get("pad_sec", 0.1))
    scope = params.get("scope", "edges")
    [inp] = sdk.fetch_inputs([src], work_dir)
    # Pass 1 — silencedetect writes silence_start/silence_end to stderr on a
    # successful run. sdk.run_ffmpeg only surfaces stderr on error, so run the
    # analysis pass directly to capture it (local to this tool; no SDK change).
    stderr = _ffmpeg_stderr(
        ["-i", str(inp),
         "-af", f"silencedetect=noise={thr}dB:d={min_sil}",
         "-f", "null", "-"],
    )
    out = work_dir / "out.mp4"

    if scope == "all":
        total = _probe_duration(stderr)
        segments = _speech_segments(stderr, total, pad)
        # Nothing to cut (no interior silence, or couldn't segment) → fall
        # through to the edges path so we still trim head/tail rather than error.
        if total and len(segments) >= 2:
            vf, af = _build_keep_filter(segments)
            args = ["-i", str(inp), "-filter_complex", f"{vf};{af}",
                    "-map", "[v]", "-map", "[a]"]
            args += _X264_AAC_MP4 + ["-y", str(out)]
            sdk.run_ffmpeg(args, timeout_s=600.0)
            _require_output(out, "ffmpeg-silence-cut")
            kept = round(sum(e - s for s, e in segments), 3)
            return {
                "output": "out.mp4",
                "metadata": _output_metadata(
                    out, format="mp4", scope="all",
                    segments_kept=len(segments),
                    removed_sec=round((total or 0) - kept, 3) if total else None,
                ),
            }

    # scope == "edges" (default) — unchanged head/tail behavior.
    start, end = _speech_bounds(stderr, pad)
    args = ["-ss", f"{start:.3f}", "-i", str(inp)]
    if end is not None and end > start:
        args += ["-to", f"{end - start:.3f}"]
    args += _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-silence-cut")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", scope="edges", trimmed_head_sec=round(start, 3),
        ),
    }


def _probe_duration(stderr: str) -> float | None:
    """Pull the total media duration from ffmpeg's stderr ('Duration: HH:MM:SS.ss')."""
    import re

    m = re.search(r"Duration:\s*(\d+):(\d+):([0-9.]+)", stderr)
    if not m:
        return None
    h, mnt, s = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def _speech_segments(stderr: str, total: float | None, pad: float) -> list[tuple[float, float]]:
    """Complement of the detected silence intervals → speech spans to KEEP.

    Each kept span is padded outward by `pad` (so cuts breathe), then
    overlapping/adjacent spans are merged. Returns [] if it can't segment.
    """
    import re

    if not total:
        return []
    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", stderr)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", stderr)]
    if not starts:
        return []
    # Pair silence intervals; a trailing unmatched start runs to EOF.
    intervals: list[tuple[float, float]] = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else total
        if e > s:
            intervals.append((max(0.0, s), min(total, e)))
    # Speech = gaps between silences across [0, total].
    speech: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in intervals:
        if s > cursor:
            speech.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < total:
        speech.append((cursor, total))
    # Pad outward + drop slivers.
    padded = [
        (max(0.0, a - pad), min(total, b + pad))
        for a, b in speech
        if (b - a) > 0.05
    ]
    if not padded:
        return []
    # Merge overlaps created by padding.
    merged = [padded[0]]
    for a, b in padded[1:]:
        pa, pb = merged[-1]
        if a <= pb + 0.02:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def _build_keep_filter(segments: list[tuple[float, float]]) -> tuple[str, str]:
    """filter_complex: trim each KEEP span (v+a), reset PTS, concat → [v],[a]."""
    v_parts, a_parts, v_labels, a_labels = [], [], [], []
    for i, (s, e) in enumerate(segments):
        v_parts.append(
            f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]"
        )
        a_parts.append(
            f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{i}]"
        )
        v_labels.append(f"[v{i}]")
        a_labels.append(f"[a{i}]")
    n = len(segments)
    concat_v = "".join(v_labels) + f"concat=n={n}:v=1:a=0[v]"
    concat_a = "".join(a_labels) + f"concat=n={n}:v=0:a=1[a]"
    vf = ";".join(v_parts) + ";" + concat_v
    af = ";".join(a_parts) + ";" + concat_a
    return vf, af


def _speech_bounds(stderr: str, pad: float) -> tuple[float, float | None]:
    """Parse silencedetect stderr → (first_speech_start, last_speech_end).

    Leading silence: if the first silence_start ≈ 0, speech begins at its
    silence_end. Trailing silence: the last silence_start (with no matching
    end before EOF) is where speech ends. Falls back to (0, None) = no trim.
    """
    import re

    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", stderr)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", stderr)]
    head = 0.0
    # Leading dead air → first silence begins at/near 0 and ends at ends[0].
    if starts and starts[0] < 0.3 and ends:
        head = max(0.0, ends[0] - pad)
    tail: float | None = None
    # Trailing dead air → more silence_starts than silence_ends means the
    # final silence runs to EOF; speech ended at that last start.
    if len(starts) > len(ends):
        tail = starts[-1] + pad
    return head, tail


_OVERLAY_POSITIONS = {
    "top-left":     "{p}:{p}",
    "top-right":    "main_w-overlay_w-{p}:{p}",
    "bottom-left":  "{p}:main_h-overlay_h-{p}",
    "bottom-right": "main_w-overlay_w-{p}:main_h-overlay_h-{p}",
    "center":       "(main_w-overlay_w)/2:(main_h-overlay_h)/2",
}


def _build_sendcmd_script(track: list[tuple[float, float, float]]) -> str:
    """Build an ffmpeg `sendcmd` script that re-positions the overlay over time
    (RC-2 S2b — subject-tracked overlay). Each keyframe (t, x, y) issues an
    `overlay x/y` command at time t; x/y are normalized 0–1 and mapped to
    ``(W-w)*x`` / ``(H-h)*y`` so the overlay stays in-bounds at any resolution.
    """
    lines = [
        f"{t:.3f} [enter] overlay x (W-w)*{x:.5f}, overlay y (H-h)*{y:.5f};"
        for (t, x, y) in track
    ]
    return "\n".join(lines) + "\n"


def _build_overlay_chain(
    scale: float,
    opacity: float,
    position: str,
    padding: int,
    x: float | None = None,
    y: float | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    sendcmd_path: str | None = None,
) -> str:
    """Build the overlay filter_complex chain.

    Additive over the original fixed-anchor behavior (RC-2): when x/y, start/end
    AND sendcmd_path are all omitted, the returned string is byte-identical to
    what shipped before, so existing ffmpeg-overlay calls are unchanged.

    - x/y (normalized 0–1) give an arbitrary position, kept in-bounds via
      ``(main_w-overlay_w)*x`` so x=1 sits flush to the right edge. When set,
      they override the anchor ``position``.
    - start_sec/end_sec gate the overlay to a time window with ``enable=``:
      a closed window uses ``between(t,s,e)``; an open-ended one (only start)
      uses ``gte(t,s)``.
    - sendcmd_path (RC-2 S2b) drives a TIME-VARYING position: the overlay starts
      at 0:0 and a `sendcmd` script re-positions it per keyframe so it FOLLOWS a
      tracked subject. Takes precedence over the static x/y.
    """
    enable = ""
    if start_sec is not None or end_sec is not None:
        s = 0.0 if start_sec is None else start_sec
        enable_expr = f"gte(t,{s})" if end_sec is None else f"between(t,{s},{end_sec})"
        enable = f":enable='{enable_expr}'"
    # Scale overlay to `scale * main_w`, force RGBA for opacity, then apply
    # alpha multiplication via colorchannelmixer.
    scale_chain = (
        f"[1:v]scale=iw*{scale}:-1,format=rgba,colorchannelmixer=aa={opacity}[ov]"
    )
    if sendcmd_path is not None:
        # sendcmd is a passthrough on the base video that dispatches timed
        # `overlay x/y` commands; overlay starts at 0:0 and follows the track.
        return (
            f"[0:v]sendcmd=f={sendcmd_path}[b];"
            f"{scale_chain};"
            f"[b][ov]overlay=x=0:y=0:format=auto{enable}[v]"
        )
    if x is not None or y is not None:
        xf = 0.0 if x is None else x
        yf = 0.0 if y is None else y
        pos_expr = f"(main_w-overlay_w)*{xf}:(main_h-overlay_h)*{yf}"
    else:
        pos_expr = _OVERLAY_POSITIONS[position].format(p=padding)
    return f"{scale_chain};[0:v][ov]overlay={pos_expr}:format=auto{enable}[v]"


@tool(
    "ffmpeg-overlay",
    media_inputs=(_OVERLAY_BASE_KEYS, _OVERLAY_ASSET_KEYS),
    schema={
        "base_url": {"type": "string", "format": "url"},
        "overlay_url": {"type": "string", "format": "url"},
        "position": {
            "type": "string",
            "enum": list(_OVERLAY_POSITIONS.keys()),
            "default": "bottom-right",
        },
        "scale": {"type": "number", "min": 0.05, "max": 1.0, "default": 0.2},
        "opacity": {"type": "number", "min": 0.0, "max": 1.0, "default": 1.0},
        "padding": {"type": "integer", "min": 0, "max": 256, "default": 16},
        # RC-2 — timed + arbitrarily-positioned PiP. All optional; omitting them
        # reproduces the original fixed-anchor, full-duration behavior exactly.
        # NOTE: "optional": True is REQUIRED — validate() treats a `min` without a
        # default/optional as a REQUIRED param, which would 400 every bare overlay.
        "x": {"type": "number", "min": 0.0, "max": 1.0, "optional": True},
        "y": {"type": "number", "min": 0.0, "max": 1.0, "optional": True},
        "start_sec": {"type": "number", "min": 0.0, "optional": True},
        "end_sec": {"type": "number", "min": 0.0, "optional": True},
        # RC-2 S2b — subject-tracked overlay: a keyframed path [{t,x,y}] the
        # overlay follows over time (the "overlay stuck to a moving subject" demo).
        "track": {
            "type": "array",
            "min": 1,
            "optional": True,
            "items": {
                "t": {"type": "number", "min": 0.0},
                "x": {"type": "number", "min": 0.0, "max": 1.0},
                "y": {"type": "number", "min": 0.0, "max": 1.0},
            },
        },
    },
    description=(
        "Overlay an image or video onto a base video. Position at one of five "
        "anchors, OR a normalized x/y (0–1), OR a `track` [{t,x,y}] keyframed path "
        "the overlay FOLLOWS over time (subject-tracked PiP). Optional "
        "start_sec/end_sec gate it to a time window. Scale is overlay-relative-to-"
        "base width. Use for watermarks, logos, lower-thirds, timed + tracked PiP."
    ),
)
def ffmpeg_overlay(params: dict, work_dir: Path, auth: dict) -> dict:
    base_url = sdk.resolve_media_input(
        params, keys=_OVERLAY_BASE_KEYS, label="a base clip URL"
    )
    over_url = sdk.resolve_media_input(
        params, keys=_OVERLAY_ASSET_KEYS, label="an overlay image/clip URL"
    )
    position = params.get("position", "bottom-right")
    scale = float(params.get("scale", 0.2))
    opacity = float(params.get("opacity", 1.0))
    padding = int(params.get("padding", 16))
    x = params.get("x")
    y = params.get("y")
    start_sec = params.get("start_sec")
    end_sec = params.get("end_sec")
    if position not in _OVERLAY_POSITIONS:
        raise ToolError(
            f"unknown position {position!r}; must be one of "
            f"{list(_OVERLAY_POSITIONS.keys())}",
            status=400,
        )
    # x/y are normalized fractions of the frame (RC-2).
    for _name, _v in (("x", x), ("y", y)):
        if _v is not None and not (0.0 <= float(_v) <= 1.0):
            raise ToolError(
                f"{_name} must be in [0,1] — x/y position the overlay as a "
                f"fraction of the frame; got {_v!r}",
                status=400,
            )
    x = None if x is None else float(x)
    y = None if y is None else float(y)
    if start_sec is not None:
        start_sec = float(start_sec)
        if start_sec < 0:
            raise ToolError("start_sec must be >= 0", status=400)
    if end_sec is not None:
        end_sec = float(end_sec)
        if end_sec < 0:
            raise ToolError("end_sec must be >= 0", status=400)
        if start_sec is not None and end_sec <= start_sec:
            raise ToolError(
                f"end_sec ({end_sec}) must be greater than start_sec ({start_sec})",
                status=400,
            )
    # RC-2 S2b — subject-tracked overlay: reduce the keyframed path to a sendcmd
    # script the overlay follows over time.
    track_raw = params.get("track")
    track: list[tuple[float, float, float]] = []
    sendcmd_path: str | None = None
    if track_raw is not None:
        if not isinstance(track_raw, list) or len(track_raw) == 0:
            raise ToolError(
                "track must be a non-empty array of {t,x,y} keyframes", status=400
            )
        for pt in track_raw:
            try:
                pt_t = float(pt["t"])
                pt_x = float(pt["x"])
                pt_y = float(pt["y"])
            except (KeyError, TypeError, ValueError):
                raise ToolError(
                    "each track keyframe needs numeric t, x, y", status=400
                )
            if not (0.0 <= pt_x <= 1.0 and 0.0 <= pt_y <= 1.0):
                raise ToolError(
                    f"track x/y must be normalized to [0,1]; got ({pt_x}, {pt_y})",
                    status=400,
                )
            track.append((pt_t, pt_x, pt_y))
        track.sort(key=lambda p: p[0])
        script_file = work_dir / "overlay_track.txt"
        script_file.write_text(_build_sendcmd_script(track))
        sendcmd_path = str(script_file)

    base, over = sdk.fetch_inputs([base_url, over_url], work_dir)
    out = work_dir / "out.mp4"
    chain = _build_overlay_chain(
        scale, opacity, position, padding, x, y, start_sec, end_sec,
        sendcmd_path=sendcmd_path,
    )
    args = [
        "-i", str(base),
        "-i", str(over),
        "-filter_complex", chain,
        "-map", "[v]",
        "-map", "0:a?",
    ] + _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-overlay")
    md_extra: dict = {}
    if track:
        md_extra["track_points"] = len(track)
    if x is not None:
        md_extra["x"] = x
    if y is not None:
        md_extra["y"] = y
    if start_sec is not None:
        md_extra["start_sec"] = start_sec
    if end_sec is not None:
        md_extra["end_sec"] = end_sec
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", position=position,
            scale=scale, opacity=opacity, padding=padding, **md_extra,
        ),
    }


# Export presets — keep the keys stable; these are user-visible.
# (width, height, fps_cap, video_bitrate_kbps, audio_only?)
_EXPORT_PRESETS: dict[str, dict] = {
    "instagram-square":    {"size": (1080, 1080), "fps": 30, "vbk": 5000},
    "instagram-portrait":  {"size": (1080, 1350), "fps": 30, "vbk": 5000},
    "tiktok-portrait":     {"size": (1080, 1920), "fps": 30, "vbk": 6000},
    "youtube-landscape":   {"size": (1920, 1080), "fps": 60, "vbk": 12000},
    "youtube-shorts":      {"size": (1080, 1920), "fps": 60, "vbk": 8000},
    "twitter":             {"size": (1200, 674),  "fps": 30, "vbk": 5000},
    "720p":                {"size": (1280, 720),  "fps": 30, "vbk": 4000},
    "1080p":               {"size": (1920, 1080), "fps": 30, "vbk": 8000},
    "mp3":                 {"audio_only": "mp3"},
    "aac":                 {"audio_only": "aac"},
    "wav":                 {"audio_only": "wav"},
    "gif":                 {},
}
_GIF_DEFAULT_FPS = 15
_GIF_DEFAULT_MAX_SIDE = 480
# Match the managed runtime's artifact size limit.
_GIF_MAX_ARTIFACT_BYTES = 128 * 1024**2


def _export_gif(inp: Path, work_dir: Path, *, fps: int, max_side: int) -> dict:
    source = _probe_stream(inp, skip_cover_art=True)
    if not isinstance(source.get("video_index"), int):
        raise ToolError("the source has no video stream", status=400)
    # Keep the output canvas stable if the source changes resolution.
    input_args = ["-reinit_filter", "0", *_DISCARD_COVER_ART, "-i", str(inp)]
    out = work_dir / "out.gif"
    with TemporaryDirectory(dir=work_dir) as scratch:
        # Let FFmpeg select the video as it does for MP4 exports. Use that same stream in both GIF passes.
        frame_checks = Path(scratch) / "frames.crc"
        log = sdk.run_ffmpeg([
            "-hide_banner", "-nostats", "-loglevel", "info", *input_args, "-an", "-sn", "-dn",
            "-filter_threads", "1", "-c:v", "wrapped_avframe", "-frames:v", "2", "-fps_mode", "passthrough",
            "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
            "-f", "framecrc", "-y", str(frame_checks),
        ])
        lines = frame_checks.read_text().splitlines()
        if sum(bool(line) and not line.startswith("#") for line in lines) < 2:
            raise ToolError("GIF export requires an animated source", status=400)
        mapping = re.match(r" +Stream #(0:([0-9]+)) -> #0:0\b", log.rpartition("Stream mapping:\n")[2])
        if mapping is None:
            raise ToolError("could not identify the video stream selected for GIF export", status=502)
        stream = mapping[1]
        if (video_index := int(mapping[2])) != source["video_index"]:
            source = _probe_stream(inp, video_index=video_index)
        headers = dict(line.split(": ", 1) for line in lines if line.startswith(("#dimensions 0: ", "#sar 0: ")))
        width, height = map(int, headers.get("#dimensions 0", "0x0").split("x"))
        if not width or not height:
            raise ToolError("the source video has no dimensions", status=400)
        sar_num, sar_den = _ratio(headers.get("#sar 0")) or (1, 1)
        # A quarter-turn inverts SAR. For square pixels, the dimensions can reveal the swap.
        if sar_num == sar_den:
            transposed = round(source["rotation"]) % 180 == 90 or (
                width != height and (width, height) == (source["height"], source["width"])
            )
        else:
            source_num, source_den = _ratio(source["sar"]) or (1, 1)
            transposed = sar_num * source_num == sar_den * source_den
        width, height = (width, height * sar_den / sar_num) if transposed else (width * sar_num / sar_den, height)
        scale = min(1, max_side / max(width, height))
        scaled_w, scaled_h = width * scale, height * scale
        w, h = max(1, round(scaled_w)), max(1, round(scaled_h))
        frame_limit = _MAX_RENDER_PIXEL_FRAMES // (2 * w * h)
        display_h = "iw/dar" if transposed else "ih"
        filters = (
            # Keep one extra frame to detect when either pass reaches the render limit.
            f"setpts=PTS-STARTPTS,fps={fps}:eof_action=pass,trim=end_frame={frame_limit + 1},"
            f"scale=w='max(1,min({w},round(min({scaled_h},{display_h})*dar)))'"
            f":h='max(1,min({h},round(min({display_h},{scaled_w}/dar))))'"
            f":flags=lanczos:eval=frame,setsar=1,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:eval=frame"
        )
        # Generate the palette separately to keep encoding memory bounded.
        palette = Path(scratch) / "palette.png"
        encoded = Path(scratch) / out.name
        sdk.run_ffmpeg([
            *input_args, "-map", stream, "-filter_threads", "1",
            "-vf", f"{filters},palettegen", "-frames:v", "1", "-update", "1",
            "-y", str(palette),
        ])
        try:
            sdk.run_ffmpeg([
                *input_args, "-i", str(palette), "-filter_complex_threads", "1",
                "-filter_complex", f"[{stream}]{filters}[gif];[gif][1:v]paletteuse[out]",
                "-map", "[out]", "-loop", "0", "-y", str(encoded),
            ], max_file_bytes=_GIF_MAX_ARTIFACT_BYTES)
        finally:
            if encoded.exists() and encoded.stat().st_size >= _GIF_MAX_ARTIFACT_BYTES:
                raise ToolError("GIF export reached the artifact size limit", status=413)
        _require_output(encoded, "ffmpeg-export", min_bytes=1)
        probe = _probe_stream(encoded)
        if probe["vcodec"] != "gif":
            raise ToolError("ffmpeg-export could not read the GIF output", status=502)
        frames = probe["video_frames"] or 0
        if frames > frame_limit:
            raise ToolError("GIF render is too large. Reduce video length, gif_fps or gif_max_side.", status=413)
        if frames < 2:
            raise ToolError(f"GIF export needs enough video for at least two frames at {fps} fps", status=400)
        encoded.replace(out)
    return {
        "output": out.name,
        "metadata": _output_metadata(
            out, format="gif", preset="gif", width=probe["width"], height=probe["height"], fps=fps,
        ),
    }


@tool(
    "ffmpeg-export",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        # `required: True` explicitly. The derivation `ToolDef.validate`
        # falls back to — "a `min` and no `default`" — cannot mark an enum
        # required, so this was read with a bare subscript and a call that
        # omitted it died as a KeyError→500 exactly like a missing source.
        # Unlike the media inputs above there is no alias to resolve here,
        # so the validator is the right place to refuse it.
        "preset": {
            "type": "string",
            "enum": list(_EXPORT_PRESETS.keys()),
            "required": True,
        },
        "crop": {
            "type": "string",
            "enum": ["letterbox", "center-crop"],
            "default": "letterbox",
        },
        # GIF delays use centiseconds. At 50 fps every frame still gets two ticks.
        "gif_fps": {
            "type": "integer", "min": 1, "max": 50, "default": _GIF_DEFAULT_FPS,
            "description": "GIF frame rate. Applies to the gif preset.",
        },
        "gif_max_side": {
            "type": "integer", "min": 1, "max": 1920, "default": _GIF_DEFAULT_MAX_SIDE,
            "description": "Longest GIF side in pixels. Preserves aspect ratio and avoids upscaling.",
        },
    },
    description=(
        "Export video using social platform, 720p, 1080p, or audio-only "
        "(mp3/aac/wav) presets. The 'gif' preset exports a continuously "
        "looping animation. Set 'gif_fps' and 'gif_max_side' to override "
        "the defaults of 15 fps and 480 pixels on the longest side. For MP4 "
        "exports, 'letterbox' preserves aspect ratio with bars, and "
        "'center-crop' fills the frame and crops overflow."
    ),
)
def ffmpeg_export(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    preset = params["preset"]
    crop = params.get("crop", "letterbox")
    cfg = _EXPORT_PRESETS.get(preset)
    if cfg is None:
        raise ToolError(
            f"unknown preset {preset!r}; must be one of "
            f"{list(_EXPORT_PRESETS.keys())}",
            status=400,
        )
    [inp] = sdk.fetch_inputs([src], work_dir)
    if preset == "gif":
        return _export_gif(
            inp, work_dir, fps=params.get("gif_fps", _GIF_DEFAULT_FPS),
            max_side=params.get("gif_max_side", _GIF_DEFAULT_MAX_SIDE),
        )
    if "audio_only" in cfg:
        ext = cfg["audio_only"]
        out = work_dir / f"out.{ext}"
        codec_map = {"mp3": "libmp3lame", "aac": "aac", "wav": "pcm_s16le"}
        args = [
            "-i", str(inp),
            "-vn",
            "-c:a", codec_map[ext],
            "-b:a", "192k",
            "-y", str(out),
        ]
        sdk.run_ffmpeg(args, timeout_s=300.0)
        _require_output(out, "ffmpeg-export", min_bytes=512)
        return {
            "output": out.name,
            "metadata": _output_metadata(
                out, format=ext, preset=preset, audio_only=True,
            ),
        }
    w, h = cfg["size"]
    fps = cfg["fps"]
    vbk = cfg["vbk"]
    out = work_dir / "out.mp4"
    if crop == "letterbox":
        vfilter = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
            f"fps={fps}"
        )
    else:
        vfilter = (
            f"scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2,"
            f"crop={w}:{h},"
            f"fps={fps}"
        )
    args = [
        "-i", str(inp),
        "-vf", vfilter,
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{vbk}k", "-maxrate", f"{vbk}k", "-bufsize", f"{vbk * 2}k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-y", str(out),
    ]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-export")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", preset=preset, crop=crop,
            width=w, height=h, fps=fps, video_bitrate_kbps=vbk,
        ),
    }


_WEBP_MAX_SIDE = 4096
_WEBP_MAX_FRAME_PIXELS = _WEBP_MAX_SIDE * 2160
_WEBP_MAX_ARTIFACT_BYTES = 128 * 1024 * 1024


def _set_webp_frame_replacement(out: Path) -> None:
    with out.open("r+b") as webp:
        header = webp.read(21)
        if header[12:16] != b"VP8X" or not header[20] & 0x02:
            raise ToolError("animated WebP requires at least two video frames", status=400)

        # FFmpeg muxes full frames with blending enabled. Set the ANMF overwrite flag
        # so transparent pixels replace the previous frame's pixels too.
        webp.seek(12)
        while chunk := webp.read(8):
            tag, size = struct.unpack("<4sI", chunk)
            next_chunk = webp.tell() + size + (size % 2)
            if tag == b"ANMF":
                webp.seek(15, 1)
                flags = webp.read(1)[0]
                webp.seek(-1, 1)
                webp.write(bytes([flags | 0x02]))
            webp.seek(next_chunk)


@tool(
    "ffmpeg-webp",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "loop": {"type": "integer", "min": 0, "max": 65535, "default": 0},
    },
    description=(
        "Encode a video as animated WebP. Set loop to 0 for infinite playback "
        "(default) or to the total number of plays, from 1 to 65535."
    ),
)
def ffmpeg_webp(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(params, keys=_VIDEO_KEYS, label="a video URL")
    [inp] = sdk.fetch_inputs([src], work_dir)
    video = _probe_real_video(inp)["video"]
    loop = params.get("loop", 0)
    out = work_dir / "out.webp"
    managed_limit = int(os.environ.get("LIVEPEER_TOOL_MAX_ARTIFACT_BYTES", "0"))
    max_bytes = min(managed_limit or _WEBP_MAX_ARTIFACT_BYTES, _WEBP_MAX_ARTIFACT_BYTES)
    # The native VP8/VP9 decoders discard WebM's separate alpha plane.
    decoder = {"vp8": "libvpx", "vp9": "libvpx-vp9"}.get(video.get("codec_name"))
    decode = [f"-c:{video['index']}", decoder] if decoder and video.get("tags", {}).get("alpha_mode") == "1" else []
    # Fit the square-pixel frame after rotation, before scale allocates it.
    width = "(max(iw,round(iw*sar)))"
    height = "(if(gt(sar,0),max(ih,round(ih/sar)),ih))"
    fit = (
        f"min(1,min({_WEBP_MAX_SIDE}/{width},"
        f"min({_WEBP_MAX_SIDE}/{height},sqrt({_WEBP_MAX_FRAME_PIXELS}/{width}/{height}))))"
    )
    video_filter = (
        f"scale='max(1,floor({width}*{fit}))':'max(1,floor({height}*{fit}))'"
        ":out_color_matrix=bt601:out_range=tv,setsar=1,format=yuv420p|yuva420p"
    )
    # The muxer assembles the frames without libwebp_anim's merging of identical frames.
    sdk.run_ffmpeg([
        *decode, "-i", str(inp), "-map", f"0:{video['index']}", "-an", "-vf", video_filter, "-c:v", "libwebp",
        "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
        "-loop", str(loop), "-fs", str(max_bytes + 1), "-y", str(out),
    ])
    _require_output(out, "ffmpeg-webp", min_bytes=21)
    metadata = _output_metadata(out, format="webp", loop=loop)
    if metadata["size_bytes"] > max_bytes:
        raise ToolError("animated WebP exceeds the maximum artifact size", status=413)
    _set_webp_frame_replacement(out)
    return {"output": out.name, "metadata": metadata}


_MIX_MAX_DELAY_MS = 30 * 60 * 1000


@tool(
    "ffmpeg-audio-mix",
    schema={
        "tracks": {
            "type": "array",
            "min": 1,
            "max": 8,
            "items": {
                "url": {"type": "string", "format": "url", "required": True},
                "volume": {"type": "number", "min": 0.0, "max": 4.0, "default": 1.0},
                "delay_ms": {"type": "integer", "min": 0, "max": _MIX_MAX_DELAY_MS, "default": 0},
            },
        },
        "format": {
            "type": "string",
            "enum": ["mp3", "aac", "wav"],
            "default": "mp3",
        },
        "duration_mode": {
            "type": "string",
            "enum": ["longest", "first", "shortest"],
            "default": "longest",
        },
    },
    description=(
        "Mix 1-8 audio tracks with per-track volume (0-4) and delay "
        "(milliseconds). Output format and duration mode configurable. "
        "Use for music + voiceover layering."
    ),
)
def ffmpeg_audio_mix(params: dict, work_dir: Path, auth: dict) -> dict:
    tracks = params["tracks"]
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= 8:
        raise ToolError("tracks must be a list of 1-8 entries", status=400)
    fmt = params.get("format", "mp3")
    dur_mode = params.get("duration_mode", "longest")
    if fmt not in ("mp3", "aac", "wav"):
        raise ToolError(f"unknown format {fmt!r}", status=400)
    if dur_mode not in ("longest", "first", "shortest"):
        raise ToolError(f"unknown duration_mode {dur_mode!r}", status=400)

    urls = [t["url"] for t in tracks]
    inputs = sdk.fetch_inputs(urls, work_dir)
    out = work_dir / f"out.{fmt}"

    args: list[str] = []
    for p in inputs:
        args.extend(["-i", str(p)])

    # Build a chain: each input → adelay,volume → [aN]; then amix all [aN].
    chain_parts: list[str] = []
    for i, t in enumerate(tracks):
        vol = float(t.get("volume", 1.0))
        delay = int(t.get("delay_ms", 0))
        legs: list[str] = []
        if delay > 0:
            # adelay needs per-channel — use 'all' to broadcast.
            legs.append(f"adelay={delay}|{delay}")
        if vol != 1.0:
            legs.append(f"volume={vol}")
        if not legs:
            legs.append("anull")
        chain_parts.append(f"[{i}:a]{','.join(legs)}[a{i}]")

    inputs_for_mix = "".join(f"[a{i}]" for i in range(len(tracks)))
    chain_parts.append(
        f"{inputs_for_mix}amix=inputs={len(tracks)}:duration={dur_mode}:"
        f"dropout_transition=2[aout]"
    )
    chain = ";".join(chain_parts)

    codec_map = {"mp3": "libmp3lame", "aac": "aac", "wav": "pcm_s16le"}
    args.extend([
        "-filter_complex", chain,
        "-map", "[aout]",
        "-c:a", codec_map[fmt],
        "-b:a", "192k",
        "-y", str(out),
    ])
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-audio-mix", min_bytes=512)
    return {
        "output": out.name,
        "metadata": _output_metadata(
            out, format=fmt, track_count=len(tracks),
            duration_mode=dur_mode,
        ),
    }


# The longest timeline ffmpeg-audio-arrange will render. `at_s` is caller-supplied and
# silence costs CPU and disk like sound does, so an absurd offset is refused up front.
_ARRANGE_MAX_OUTPUT_S = 1800.0
_ARRANGE_CODECS = {"mp3": "libmp3lame", "aac": "aac", "wav": "pcm_s16le"}


def _arrange_number(index: int, segment: dict, key: str) -> float | None:
    """A segment's time field, or None when absent. Refuses anything but a finite number."""
    if key not in segment:
        return None
    value = segment[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ToolError(f"segments[{index}]: {key} must be a number of seconds", status=400)
    return float(value)


def _arrange_window(index: int, segment: object) -> tuple[float, float | None, int]:
    """Return the source window and output delay in milliseconds."""
    if not isinstance(segment, dict):
        raise ToolError(f"segments[{index}] must be an object", status=400)
    url = segment.get("url")
    if not isinstance(url, str) or not url:
        raise ToolError(f"segments[{index}]: url is required", status=400)
    at_s = _arrange_number(index, segment, "at_s")
    if at_s is None or at_s < 0:
        raise ToolError(f"segments[{index}]: at_s is required and must be 0 or more", status=400)
    if at_s >= _ARRANGE_MAX_OUTPUT_S or round(at_s * 1000) >= _ARRANGE_MAX_OUTPUT_S * 1000:
        raise ToolError(
            f"the arrangement is too long: segments[{index}].at_s "
            f"must be under {_ARRANGE_MAX_OUTPUT_S:g}s",
            status=400,
        )
    in_s = _arrange_number(index, segment, "in_s") or 0.0
    if in_s < 0:
        raise ToolError(f"segments[{index}]: in_s must be 0 or more", status=400)
    out_s = _arrange_number(index, segment, "out_s")
    if out_s is not None and out_s <= in_s:
        raise ToolError(
            f"segments[{index}]: out_s ({out_s:g}) must be greater than in_s ({in_s:g})", status=400,
        )
    return in_s, out_s, round(at_s * 1000)


def _arrange_source_end(index: int, path: Path, in_s: float) -> float:
    """The second the source's audio ends. A section that starts there or later is refused
    here: atrim would otherwise yield nothing and the output would be wrong with a success."""
    profile = _probe_stream(path)
    if not profile["has_audio"]:
        raise ToolError(f"segments[{index}]: the source has no audio stream", status=400)
    source_end = profile["audio_duration"] or profile["duration"]
    if not source_end:
        raise ToolError(f"segments[{index}]: could not read the length of the source", status=400)
    if in_s >= source_end:
        raise ToolError(
            f"segments[{index}]: in_s ({in_s:g}) is past the end of the source ({source_end:.3f}s)",
            status=400,
        )
    return source_end


@tool(
    "ffmpeg-audio-arrange",
    schema={
        "segments": {
            "type": "array",
            "min": 1,
            "max": 8,
            "required": True,
            "items": {
                "url": {"type": "string", "format": "url", "required": True},
                "in_s": {"type": "number", "min": 0.0, "optional": True},
                "out_s": {"type": "number", "optional": True},
                "at_s": {"type": "number", "min": 0.0},
            },
        },
        "format": {
            "type": "string",
            "enum": ["mp3", "aac", "wav"],
            "default": "mp3",
        },
    },
    description=(
        "Place 1-8 audio sections on one timeline. Each segment plays its source from "
        "in_s (default 0) to out_s (default the source's end) starting at at_s on the "
        "output. The output ends when the last segment ends. Use for a song section "
        "(in_s) or sounds in sequence (at_s)."
    ),
)
def ffmpeg_audio_arrange(params: dict, work_dir: Path, auth: dict) -> dict:
    segments = params.get("segments")
    if not isinstance(segments, list) or not 1 <= len(segments) <= 8:
        raise ToolError("segments must be a list of 1-8 entries", status=400)
    fmt = params.get("format", "mp3")
    if fmt not in _ARRANGE_CODECS:
        raise ToolError(f"unknown format {fmt!r}", status=400)
    windows = [_arrange_window(i, segment) for i, segment in enumerate(segments)]

    inputs = sdk.fetch_inputs([segment["url"] for segment in segments], work_dir)
    # Each source's own end replaces an out_s beyond it, so the length below is what plays.
    ends: list[float] = []
    for i, (in_s, out_s, _delay_ms) in enumerate(windows):
        source_end = _arrange_source_end(i, inputs[i], in_s)
        ends.append(source_end if out_s is None else min(out_s, source_end))
    total_s = max(
        delay_ms / 1000 + (end - in_s)
        for (in_s, _out_s, delay_ms), end in zip(windows, ends)
    )
    if total_s > _ARRANGE_MAX_OUTPUT_S:
        raise ToolError(
            f"the arrangement is too long: {total_s:g}s, the limit is {_ARRANGE_MAX_OUTPUT_S:g}s",
            status=400,
        )

    chain: list[str] = []
    args: list[str] = []
    for i, ((in_s, _out_s, delay_ms), end) in enumerate(zip(windows, ends)):
        args.extend(["-i", str(inputs[i])])
        legs = [
            f"atrim=start={in_s:.6f}:end={end:.6f}",
            "asetpts=PTS-STARTPTS",
            # One format for every leg: the sources may differ in rate and channels.
            "aformat=sample_rates=48000:channel_layouts=stereo",
        ]
        if delay_ms > 0:
            legs.append(f"adelay=delays={delay_ms}:all=1")
        chain.append(f"[{i}:a]{','.join(legs)}[a{i}]")
    mix_inputs = "".join(f"[a{i}]" for i in range(len(segments)))
    # normalize=0: amix otherwise turns a segment down by how many others are in the mix.
    chain.append(f"{mix_inputs}amix=inputs={len(segments)}:duration=longest:normalize=0[aout]")

    out = work_dir / f"out.{fmt}"
    args.extend([
        "-filter_complex", ";".join(chain),
        "-map", "[aout]",
        "-c:a", _ARRANGE_CODECS[fmt],
        "-b:a", "192k",
        "-y", str(out),
    ])
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-audio-arrange", min_bytes=512)
    measured = _probe_stream(out)["duration"]
    return {
        "output": out.name,
        "metadata": _output_metadata(
            out, format=fmt, segment_count=len(segments),
            duration_sec=round(measured or total_s, 3),
        ),
    }


@tool(
    "ffmpeg-loop",
    media_inputs=(_VIDEO_KEYS,),
    exactly_one=("count", "target_duration_sec"),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "count": {"type": "integer", "min": 2, "max": 100, "optional": True},
        "target_duration_sec": {
            "type": "number", "min": 0.1, "max": 600.0, "optional": True,
        },
    },
    description=(
        "Repeat a clip N times (count) or until target_duration_sec is "
        "reached. Supply exactly one. The final clip is trimmed to fit "
        "when target_duration_sec is used."
    ),
)
def ffmpeg_loop(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    by_count = "count" in params
    count = params.get("count")
    target = params.get("target_duration_sec")
    if by_count == ("target_duration_sec" in params) or (not by_count and target is None):
        raise ToolError(
            "ffmpeg-loop requires exactly one of count or target_duration_sec",
            status=400,
        )
    if by_count and (type(count) is not int or not 2 <= count <= 100):
        raise ToolError("count must be an integer in [2,100]", status=400)
    [inp] = sdk.fetch_inputs([src], work_dir)
    out = work_dir / "out.mp4"
    if by_count:
        # -stream_loop N before -i loops the input N times. Then re-encode
        # to make the output a clean mp4 (copy doesn't always work cross-loop).
        args = [
            "-stream_loop", str(count - 1),
            "-i", str(inp),
        ] + _X264_AAC_MP4 + ["-y", str(out)]
    else:
        # Loop with -t — ffmpeg will keep looping until -t seconds elapse.
        secs = float(target)
        args = [
            "-stream_loop", "-1",
            "-i", str(inp),
            "-t", f"{secs:.3f}",
        ] + _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=600.0)
    _require_output(out, "ffmpeg-loop")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", count=count,
            target_duration_sec=target,
        ),
    }


@tool(
    "ffmpeg-burn-subtitles",
    media_inputs=(_VIDEO_KEYS,),
    exactly_one=("srt_url", "cues"),
    schema={
        "source_url": {"type": "string", "format": "url"},
        "srt_url": {"type": "string", "format": "url", "optional": True},
        "cues": {
            "type": "array",
            "min": 1,
            "optional": True,
            "items": {
                "start_sec": {"type": "number", "min": 0.0},
                "end_sec": {"type": "number", "min": 0.0},
                "text": {"type": "string", "min": 1, "max": 240},
            },
        },
        "font_size": {"type": "integer", "min": 12, "max": 72, "default": 28},
        "font_color": {"type": "string", "default": "white"},
        "outline": {"type": "integer", "min": 0, "max": 6, "default": 2},
        "position": {
            "type": "string",
            "enum": ["top", "bottom"],
            "default": "bottom",
        },
        "fade_in_ms": {"type": "integer", "min": 0, "max": 5000, "default": 0},
    },
    description=(
        "Burn subtitles into the video. Provide either srt_url (a .srt "
        "file URL) or inline cues ([{start_sec, end_sec, text}]). "
        "fade_in_ms fades each cue in over that many milliseconds. "
        "Output is a new MP4 with the captions rendered into the frame."
    ),
)
def ffmpeg_burn_subtitles(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(
        params, keys=_VIDEO_KEYS, label="a video URL"
    )
    srt_url = params.get("srt_url")
    cues = params.get("cues")
    if (srt_url is None) == (cues is None):
        raise ToolError(
            "ffmpeg-burn-subtitles requires exactly one of srt_url or cues",
            status=400,
        )
    font_size = int(params.get("font_size", 28))
    font_color = str(params.get("font_color", "white"))
    outline = int(params.get("outline", 2))
    position = params.get("position", "bottom")
    if position not in ("top", "bottom"):
        raise ToolError(f"unknown position {position!r}", status=400)
    fade_in_ms = params.get("fade_in_ms", 0)
    if type(fade_in_ms) is not int or not 0 <= fade_in_ms <= _MAX_FADE_IN_MS:
        raise ToolError(f"fade_in_ms must be an integer from 0 to {_MAX_FADE_IN_MS}", status=400)
    if any(c in font_color for c in (",", ";", "'", "\"", "\\", " ")):
        # Used inside the subtitles filter style string — sanitize.
        raise ToolError("font_color contains unsafe characters", status=400)

    srt_text = _cues_to_srt(cues) if cues is not None else None

    inputs = [src]
    if srt_url is not None:
        inputs.append(srt_url)
    fetched = sdk.fetch_inputs(inputs, work_dir)
    inp = fetched[0]
    if srt_url is not None:
        srt_path = fetched[1].with_suffix(".srt")
        fetched[1].rename(srt_path)
    else:
        srt_path = work_dir / "inputs" / "cues.srt"
        srt_path.parent.mkdir(parents=True, exist_ok=True)
        srt_path.write_text(srt_text, encoding="utf-8")

    # Alignment: 2=bottom-center, 8=top-center (libass numpad).
    align = 8 if position == "top" else 2
    with srt_path.open("rb") as fh:
        head = fh.read(_CAPTION_FONT_SCAN_BYTES).decode("utf-8", errors="replace")
    font_name = _caption_font(head)
    font_part = f"FontName={font_name}," if font_name else ""
    style = (
        f"{font_part}FontSize={font_size},PrimaryColour=&H00{_color_to_bgr(font_color)},"
        f"OutlineColour=&H00000000,Outline={outline},"
        f"BorderStyle=1,Alignment={align},MarginV=40"
    )
    sub_path = srt_path
    if fade_in_ms:
        # ffmpeg's SRT decoder keeps {\anN}, <font color> and <b> but drops {\fad}, so a fade needs an .ass file. ffmpeg
        # itself converts the .srt (same header and tag translation the subtitles filter would use), then each line
        # gets the fade. -f srt: an srt_url file is read as SRT only, never probed as some other format.
        sub_path = srt_path.with_suffix(".ass")
        sdk.run_ffmpeg(["-f", "srt", "-i", str(srt_path), "-y", str(sub_path)], timeout_s=60.0)
        sub_path.write_text(_fade_ass(sub_path.read_text(encoding="utf-8"), fade_in_ms), encoding="utf-8")
    out = work_dir / "out.mp4"
    # The subtitles filter requires forward-slash paths and escaped colons.
    srt_for_filter = str(sub_path).replace("\\", "/").replace(":", r"\:")
    args = [
        "-i", str(inp),
        "-vf", f"subtitles='{srt_for_filter}':force_style='{style}'",
    ] + _X264_AAC_MP4 + ["-y", str(out)]
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-burn-subtitles")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4",
            cue_count=(len(cues) if cues else None),
            srt_url=srt_url,
            font_size=font_size, position=position,
            fade_in_ms=fade_in_ms,
        ),
    }


_MAX_FADE_IN_MS = 5000


def _fade_ass(ass: str, fade_in_ms: int) -> str:
    """Prefix the text of every Dialogue line with {\\fad(fade_in_ms,0)}.

    The Text field is the tenth and last, so it is everything after the ninth comma; commas inside the text stay.
    """
    lines = []
    for line in ass.splitlines():
        if line.startswith("Dialogue:"):
            fields = line.split(",", 9)
            if len(fields) == 10:
                fields[9] = f"{{\\fad({fade_in_ms},0)}}" + fields[9]
                line = ",".join(fields)
        lines.append(line)
    return "\n".join(lines) + "\n"


# How much of an SRT _caption_font looks at. srt_url content is arbitrary and can be
# large; the script of a caption file shows in its first cues.
_CAPTION_FONT_SCAN_BYTES = 256 * 1024

_KANA = ((0x3041, 0x3096), (0x309D, 0x309F), (0x30A1, 0x30FA), (0x30FD, 0x30FF),
         (0x31F0, 0x31FF), (0xFF66, 0xFF9F))
_HANGUL = ((0x1100, 0x11FF), (0x3131, 0x318E), (0xA960, 0xA97F), (0xAC00, 0xD7FF),
           (0xFFA0, 0xFFDC))
_HAN = ((0x2E80, 0x2FDF), (0x3105, 0x312F), (0x31A0, 0x31BF), (0x3400, 0x4DBF),
        (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x323AF))


def _in(cp: int, ranges) -> bool:
    return any(lo <= cp <= hi for lo, hi in ranges)


def _caption_font(text: str) -> str | None:
    """Pick a libass FontName for the caption text, or None to keep the default.

    The container's default font (DejaVu) has no CJK glyphs, so Chinese,
    Japanese and Korean cues came out as blank boxes. The script with the most
    characters decides, so one stray の or a Korean brand name inside a Chinese
    file does not flip every cue to another language's glyph variants. Han characters
    alone, and bopomofo, map to Simplified Chinese (Noto Sans CJK SC also draws
    Traditional characters). The katakana middle dot and long-vowel mark are
    shared punctuation and do not count as Japanese. Text with no CJK keeps the
    default font, so Latin captions render exactly as before.
    """
    kana = hangul = han = 0
    for ch in text:
        cp = ord(ch)
        if cp in (0x30FB, 0x30FC):
            continue
        if _in(cp, _KANA):
            kana += 1
        elif _in(cp, _HANGUL):
            hangul += 1
        elif _in(cp, _HAN):
            han += 1
    if not (kana or hangul or han):
        return None
    # Kana or Hangul amounting to at least a tenth of the Han text marks the
    # language; a lone の in a Chinese file (well under a tenth) does not.
    jp = kana * 10 >= han and kana > 0
    kr = hangul * 10 >= han and hangul > 0
    if jp and (not kr or kana >= hangul):
        return "Noto Sans CJK JP"
    if kr:
        return "Noto Sans CJK KR"
    return "Noto Sans CJK SC"


def _cues_to_srt(cues: list[dict]) -> str:
    """Convert inline cue list to .srt text. Each cue: {start_sec, end_sec, text}."""
    if not isinstance(cues, list) or not cues:
        raise ToolError("cues must be a non-empty list of {start_sec, end_sec, text}", status=400)
    lines: list[str] = []
    for i, c in enumerate(cues, 1):
        # A malformed cue is the caller's input, never a tool crash: an unguarded
        # c["start_sec"] raised KeyError and the runner answered HTTP 500
        # ("unhandled tool error: 'start_sec'") instead of a 400 that says what to fix.
        if not isinstance(c, dict):
            raise ToolError(f"cue {i}: must be an object {{start_sec, end_sec, text}}", status=400)
        missing = [k for k in ("start_sec", "end_sec", "text") if c.get(k) is None]
        if missing:
            raise ToolError(
                f"cue {i}: missing {', '.join(missing)} (each cue is {{start_sec, end_sec, text}})",
                status=400,
            )
        try:
            s = float(c["start_sec"])
            e = float(c["end_sec"])
        except (TypeError, ValueError):
            raise ToolError(f"cue {i}: start_sec and end_sec must be numbers of seconds", status=400)
        if not (math.isfinite(s) and math.isfinite(e)) or s < 0:
            raise ToolError(f"cue {i}: start_sec and end_sec must be finite and 0 or more", status=400)
        if e <= s:
            raise ToolError(
                f"cue {i}: end_sec ({e}) must be > start_sec ({s})",
                status=400,
            )
        text = str(c["text"]).strip()
        if not text:
            raise ToolError(f"cue {i}: text is empty", status=400)
        lines.append(str(i))
        lines.append(f"{_to_srt_time(s)} --> {_to_srt_time(e)}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def _to_srt_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds - int(seconds)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


_NAMED_COLORS_BGR = {
    "white":  "FFFFFF",
    "black":  "000000",
    "yellow": "00FFFF",  # libass uses BGR
    "red":    "0000FF",
    "green":  "00FF00",
    "blue":   "FF0000",
    "cyan":   "FFFF00",
    "magenta": "FF00FF",
}


def _color_to_bgr(name: str) -> str:
    """Map a color name to a 6-hex BGR string for libass styles."""
    return _NAMED_COLORS_BGR.get(name.lower(), "FFFFFF")


def _grid_frame_rate(profile: dict) -> float:
    fps = _fps_value(profile.get("avg_fps")) or 25
    time_base = _fps_value(profile.get("time_base"))
    # Some VFR files report the timestamp clock frequency as their frame rate.
    if fps > 60 and time_base and fps * time_base >= 1:
        frames, duration = profile.get("video_frames"), profile.get("video_duration")
        return frames / duration if frames and duration and math.isfinite(duration) else 25
    return fps


_GRID_MAX_CANVAS_PIXELS = 4096 * 2160


@tool(
    "ffmpeg-grid",
    schema={
        "items": {
            "type": "array",
            "items": "url",
            "min": 2,
            "max": 16,
        },
        "columns": {"type": "integer", "min": 1, "max": 6, "default": 2},
        "tile_width": {"type": "integer", "min": 64, "max": 1920, "default": 540},
        "gap_px": {"type": "integer", "min": 0, "max": 64, "default": 0},
        "background": {"type": "string", "default": "black"},
    },
    description=(
        "Arrange 2-16 clips/images in a rows×cols grid. Each tile is "
        "scaled to tile_width (height auto, fit). The output is the "
        "shortest video's duration when items include video; for "
        "image-only grids it's a 1-second still."
    ),
)
def ffmpeg_grid(params: dict, work_dir: Path, auth: dict) -> dict:
    items = params["items"]
    if not isinstance(items, list) or not 2 <= len(items) <= 16:
        raise ToolError("items must be a list of 2-16 URLs", status=400)
    columns = int(params.get("columns", 2))
    tile_w = int(params.get("tile_width", 540))
    gap = int(params.get("gap_px", 0))
    background = sdk.validate_drawtext_color(params.get("background", "black"), ffmpeg_syntax=True)
    if columns < 1 or columns > 6:
        raise ToolError("columns must be in [1,6]", status=400)

    n = len(items)
    rows = (n + columns - 1) // columns
    # Match the even dimensions required by the scale filter (force_divisible_by=2).
    tile_w -= tile_w % 2
    tile_h = (tile_w * 9 // 32) * 2
    canvas_w = columns * tile_w + (columns - 1) * gap
    canvas_h = rows * tile_h + (rows - 1) * gap
    if canvas_w * canvas_h > _GRID_MAX_CANVAS_PIXELS:
        raise ToolError("grid canvas is too large. Reduce tile_width or gap_px.", status=400)

    inputs = sdk.fetch_inputs(items, work_dir)
    out = work_dir / "out.mp4"

    profiles = [_probe_stream(path, grid=True) for path in inputs]
    extensions = [sdk.url_extension(url) for url in items]
    if any(not profile.get("format_name") and not ext for profile, ext in zip(profiles, extensions)):
        raise ToolError("could not identify a grid input without a filename extension", status=502)
    stills = [
        profile["is_still"] if profile.get("format_name")
        else ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp")
        for profile, ext in zip(profiles, extensions)
    ]
    video_rates = [_grid_frame_rate(profile) for profile, still in zip(profiles, stills) if not still]
    # A shared frame rate lets xstack keep the shortest video's last frame
    # on screen for its full duration when the inputs have different rates.
    fps = f"{max(video_rates, default=25):.9g}"
    args: list[str] = []
    for path in inputs:
        args.extend(["-i", str(path)])

    # Stills and empty tiles stay live so only video inputs can stop the stack.
    hold_still = f",tpad=stop=-1:stop_mode=clone,fps={fps}"
    # Start videos together. Normalize their rates before scale, which can
    # drop EOF timestamps.
    video_rate = f"setpts=PTS-STARTPTS,fps={fps},"
    filters = [
        f"[{i}:{profile.get('video_index', 'v:0')}]{'' if still else video_rate}"
        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease"
        f":force_divisible_by=2,"
        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:{background},"
        f"setsar=1{hold_still if still else ''}[v{i}]"
        for i, (profile, still) in enumerate(zip(profiles, stills))
    ]
    total_slots = rows * columns
    for k in range(n, total_slots):
        args.extend(["-f", "lavfi", "-i", f"color=c={background}:s={tile_w}x{tile_h}:r={fps}"])
        filters.append(f"[{k}:v]setsar=1[v{k}]")

    layout = []
    for i in range(total_slots):
        row, col = divmod(i, columns)
        layout.append(f"{col * (tile_w + gap)}_{row * (tile_h + gap)}")
    stack_inputs = "".join(f"[v{i}]" for i in range(total_slots))
    filters.append(
        f"{stack_inputs}xstack=inputs={total_slots}:"
        f"layout={'|'.join(layout)}:fill={background}:shortest=1[vout]"
    )

    args.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        *(["-t", "1"] if all(stills) else []),
        "-movflags", "+faststart",
        "-y", str(out),
    ])
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-grid")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", item_count=n, columns=columns, rows=rows,
            tile_width=tile_w, gap_px=gap, background=background,
        ),
    }


def _mux_video_end(path: Path, profile: dict, work_dir: Path, *, replace: bool) -> float:
    duration = profile.get("video_duration")
    if duration and math.isfinite(duration):
        # FFmpeg bases the copied MPEG-TS video timestamps on the earliest
        # selected stream. Replace mode selects only video from this input.
        if replace and profile.get("format_name") == "mpegts":
            return duration
        return duration + max(
            0, profile.get("video_start", 0) - profile.get("container_start", 0),
        )
    # Some formats lack a video stream duration. Measure it by copying the
    # video packets to MP4, independently of the original audio's length.
    video_only = work_dir / "video-duration.mp4"
    try:
        sdk.run_ffmpeg([
            "-i", str(path), "-map", "0:v:0", "-c:v", "copy", "-y", str(video_only),
        ])
        measured = _probe_stream(video_only)
    finally:
        video_only.unlink(missing_ok=True)
    duration = measured.get("video_duration")
    if not duration or not math.isfinite(duration):
        raise ToolError("could not determine the video duration for audio fill", status=502)
    return duration + max(0, measured["video_start"])


@tool(
    "ffmpeg-mux",
    media_inputs=(_MUX_VIDEO_KEYS, _MUX_AUDIO_KEYS),
    schema={
        "video_url": {"type": "string", "format": "url"},
        "audio_url": {"type": "string", "format": "url"},
        "audio_mode": {
            "type": "string",
            "enum": ["replace", "mix"],
            "default": "replace",
        },
        "music_volume": {
            "type": "number", "min": 0.0, "max": 4.0, "default": 1.0,
            "optional": True,
        },
        "video_volume": {
            "type": "number", "min": 0.0, "max": 4.0, "default": 1.0,
            "optional": True,
        },
        "shortest": {"type": "boolean", "default": True, "optional": True},
        "audio_fill": {
            "type": "string",
            "enum": ["none", "pad", "loop"],
            "default": "none",
            "optional": True,
        },
    },
    description=(
        "Mux an audio track onto a video. mode='replace' drops the "
        "video's original audio; mode='mix' layers the new audio under "
        "the video's existing track at the specified volumes. "
        "audio_fill fits the audio to the video length: 'pad' extends a "
        "shorter audio track with silence (so the video is never "
        "truncated and there is no silent gap from a cut); 'loop' repeats "
        "the audio to cover the full video (use for a continuous music "
        "bed so it doesn't stop before the video ends); 'none' (default) "
        "leaves lengths as-is. With pad/loop the video bounds the output "
        "length. Output is an MP4. Use as the final compose step in a "
        "(video + voice + music) → final asset pipeline."
    ),
)
def ffmpeg_mux(params: dict, work_dir: Path, auth: dict) -> dict:
    """Final compose: video track + audio track → MP4 with new audio."""
    v_url = sdk.resolve_media_input(
        params, keys=_MUX_VIDEO_KEYS, label="a video URL"
    )
    a_url = sdk.resolve_media_input(
        params, keys=_MUX_AUDIO_KEYS, label="an audio URL"
    )
    mode = params.get("audio_mode", "replace")
    if mode not in ("replace", "mix"):
        raise ToolError(
            f"unknown audio_mode {mode!r}; must be 'replace' or 'mix'",
            status=400,
        )
    music_vol = float(params.get("music_volume", 1.0))
    video_vol = float(params.get("video_volume", 1.0))
    shortest = bool(params.get("shortest", True))
    audio_fill = params.get("audio_fill", "none")
    if audio_fill not in ("none", "pad", "loop"):
        raise ToolError(
            f"unknown audio_fill {audio_fill!r}; must be 'none', 'pad', or 'loop'",
            status=400,
        )

    [v_path, a_path] = sdk.fetch_inputs([v_url, a_url], work_dir)
    out = work_dir / "out.mp4"

    # LPA-541: `mix` needs the video's own audio. A video with none (clips from a silent model) has nothing to mix under, so
    # the new track simply becomes its audio, at full level: in `mix`, music_volume is how far the bed sits UNDER the film's
    # sound, and here there is none to sit under. The result's metadata says which mode and level ran.
    profile = _probe_stream(v_path) if mode == "mix" or audio_fill != "none" else {}
    if mode == "mix" and not profile.get("has_audio"):
        mode, music_vol = "replace", 1.0

    # End filled audio at the picture's end. Trimming the audio alone avoids
    # dropping copied video frames or hanging in -shortest on some builds.
    trim = (
        f"atrim=end={_mux_video_end(v_path, profile, work_dir, replace=mode == 'replace'):.6f}"
        if audio_fill != "none" else None
    )
    # 'loop' repeats the input audio via -stream_loop placed BEFORE its -i.
    loop_args = ["-stream_loop", "-1"] if audio_fill == "loop" else []

    new_legs = ["apad"] if audio_fill == "pad" else []
    chain = ""
    if mode == "replace":
        if music_vol != 1.0:
            new_legs.append(f"volume={music_vol}")
        if trim:
            new_legs.append(trim)
        if new_legs:
            chain = f"[1:a]{','.join(new_legs)}[aout]"
    else:
        # With pad/loop, keep the mix running after the original audio ends.
        mix_duration = "shortest" if shortest and not trim else "longest"
        new_legs.append(f"volume={music_vol}")
        audio_end = f",{trim}" if trim else ""
        chain = (
            f"[0:a]volume={video_vol}[a0];"
            f"[1:a]{','.join(new_legs)}[a1];"
            f"[a0][a1]amix=inputs=2:duration={mix_duration}:"
            # normalize=0: amix otherwise halves both legs, so the film's own sound came out at half level. The limiter
            # keeps the sum (speech at 1.0 plus a music bed) from clipping; latency=1 takes back the limiter's own 5ms
            # look-ahead, which otherwise left the mixed sound 5ms behind the picture (measured on staging).
            f"dropout_transition=2:normalize=0,alimiter=limit=0.95:latency=1{audio_end}[aout]"
        )

    args = ["-i", str(v_path), *loop_args, "-i", str(a_path)]
    if chain:
        args.extend(["-filter_complex", chain])
    args.extend([
        "-map", "0:v:0", "-map", "[aout]" if chain else "1:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
    ])
    if shortest and not trim:
        args.append("-shortest")
    args.extend(["-y", str(out)])
    sdk.run_ffmpeg(args, timeout_s=300.0)
    _require_output(out, "ffmpeg-mux")
    return {
        "output": "out.mp4",
        "metadata": _output_metadata(
            out, format="mp4", audio_mode=mode,
            music_volume=music_vol, video_volume=video_vol,
            shortest=shortest, audio_fill=audio_fill,
        ),
    }


# ── ffprobe-info — duration / stream metadata for a video or audio file ──────
#
# The caller that needs this is storyboard's director_retime: tail_offset and
# target_duration are relative to a clip's length, and nothing else returns it.
# A `tool-ffprobe` package exists beside this one, but it was never deployed and
# cannot be: it runs ffprobe against the REMOTE url (whitelist https,tls,tcp)
# instead of the guarded download every live tool uses, and it returns
# `{metadata, info}` with neither `output` nor `passthrough_url`, which
# ToolApp.handle and the adapter both reject. This version fetches through
# `sdk.fetch_inputs` (SSRF guard, size cap, container check) and probes the
# local file under the `file,crypto,data` whitelist, like `_probe_stream`.
#
# Wire shape: the full probe is written to probe.json (the adapter uploads it as
# the output `url`), and the headline numbers ride in `metadata`, which is the
# only part of a tool's result the adapter forwards besides the url. A caller
# reads `data.data.metadata.duration_sec`.

_PROBE_KEYS = ("source_url", "video_url", "audio_url", "url")


def _parse_fps(rate: object) -> float | None:
    """ffprobe's '30/1' / '24000/1001' frame rate as a float, or None.

    '0/0' (unknown) and '0/1' (a still) are None rather than 0.0: a caller
    reading fps expects a usable playback rate.
    """
    if rate is None:
        return None
    text = str(rate)
    try:
        if "/" in text:
            num, den = (float(p) for p in text.split("/", 1))
            value = num / den if den else 0.0
        else:
            value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _shape_probe(probe: dict) -> dict:
    """Narrow ffprobe's JSON to a stable shape (the tool-ffprobe contract)."""
    fmt = probe.get("format") or {}
    streams = [s for s in (probe.get("streams") or []) if isinstance(s, dict)]
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = 0.0
    for candidate in (fmt.get("duration"), (video or {}).get("duration"), (audio or {}).get("duration")):
        try:
            duration = float(candidate)
        except (TypeError, ValueError):
            continue
        if duration > 0:
            break
    try:
        bitrate = int(fmt["bit_rate"]) if fmt.get("bit_rate") is not None else None
    except (TypeError, ValueError):
        bitrate = None

    extent = _probe_extent(fmt, streams)
    return {
        "duration_sec": round(max(duration, 0.0), 4),
        "container_format": fmt.get("format_name"),
        "bitrate": bitrate,
        "video": None if video is None else {
            "width": _int_or_none(video.get("width")) or 0,
            "height": _int_or_none(video.get("height")) or 0,
            "fps": _parse_fps(video.get("r_frame_rate") or video.get("avg_frame_rate")),
            "codec_name": video.get("codec_name") or "",
        },
        "audio": None if audio is None else {
            "codec_name": audio.get("codec_name") or "",
            "sample_rate": _int_or_none(audio.get("sample_rate")),
            "channels": _int_or_none(audio.get("channels")),
        },
        "has_audio": audio is not None,
        **extent,
    }


def _positive_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    # NaN and inf are not measurements.
    return number if 0 < number < float("inf") else None


def _probe_extent(fmt: dict, streams: list[dict]) -> dict:
    """The MAXIMUM extent over the whole file (additive; the legacy fields above
    keep their meaning).

    `duration_sec` and `video` describe the container header and the first video
    stream, so a short header over a long stream, or a tiny stream 0 before a
    4K60 stream 1, under-measures the file. A caller that prices from the probe
    reads these maxima instead.
    """
    durations: list[float] = []
    fmt_duration = _positive_float(fmt.get("duration"))
    if fmt_duration is not None:
        durations.append(fmt_duration)

    summary: list[dict] = []
    video_count = audio_count = 0
    fps_values: list[float] = []
    widths: list[int] = []
    heights: list[int] = []
    pixels: list[int] = []
    for s in streams:
        kind = s.get("codec_type")
        stream_duration = _positive_float(s.get("duration"))
        fps = None
        width = height = None
        if kind == "video":
            video_count += 1
            fps = _parse_fps(s.get("r_frame_rate"))
            avg = _parse_fps(s.get("avg_frame_rate"))
            fps_candidates = [f for f in (fps, avg) if f is not None]
            fps = max(fps_candidates) if fps_candidates else None
            width = _int_or_none(s.get("width")) or 0
            height = _int_or_none(s.get("height")) or 0
            widths.append(width)
            heights.append(height)
            pixels.append(width * height)
            if fps is not None:
                fps_values.append(fps)
            # A frame count over the frame rate bounds a stream whose own
            # duration tag is missing or understated.
            frames = _int_or_none(s.get("nb_frames"))
            frame_rate = _parse_fps(s.get("avg_frame_rate")) or fps
            if frames and frames > 0 and frame_rate and (stream_duration is None or stream_duration < frames / frame_rate):
                stream_duration = max(stream_duration or 0.0, frames / frame_rate)
        elif kind == "audio":
            audio_count += 1
        if stream_duration is not None:
            durations.append(stream_duration)
        summary.append({
            "codec_type": kind if isinstance(kind, str) else None,
            "duration": None if stream_duration is None else round(stream_duration, 4),
            "fps": None if fps is None else round(fps, 4),
            "width": width,
            "height": height,
        })

    return {
        "duration_max_sec": round(max(durations, default=0.0), 4),
        "video_stream_count": video_count,
        "audio_stream_count": audio_count,
        "fps_max": round(max(fps_values), 4) if fps_values else None,
        "width_max": max(widths, default=0),
        "height_max": max(heights, default=0),
        "pixels_max": max(pixels, default=0),
        "streams_summary": summary[:32],
    }


@tool(
    "ffprobe-info",
    media_inputs=(_PROBE_KEYS,),
    schema={
        "source_url": {"type": "string", "format": "url"},
    },
    description=(
        "Probe a video or audio file: duration_sec, video width/height/fps/codec, "
        "audio codec/sample rate/channels, container format, bitrate. Headline "
        "fields are in metadata; the full probe is the output JSON."
    ),
)
def ffprobe_info(params: dict, work_dir: Path, auth: dict) -> dict:
    src = sdk.resolve_media_input(params, keys=_PROBE_KEYS, label="a video or audio URL")
    [inp] = sdk.fetch_inputs([src], work_dir)
    try:
        proc = subprocess.run(
            ["ffprobe", *sdk.ffprobe_with_protocol_whitelist(
                ["-v", "error", "-print_format", "json",
                 "-show_streams", "-show_format", str(inp)])],
            capture_output=True, text=True, timeout=30, check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as e:
        raise ToolError("ffprobe timed out after 30s", status=504) from e
    if proc.returncode != 0:
        logger.warning("ffprobe-info exit %d: %s", proc.returncode, (proc.stderr or "")[:300])
        raise ToolError(
            f"ffprobe could not read the file (exit {proc.returncode}) — it is not a media container ffprobe understands",
            status=400,
        )
    try:
        shaped = _shape_probe(json.loads(proc.stdout or "{}"))
    except json.JSONDecodeError as e:
        raise ToolError("ffprobe returned non-JSON output", status=502) from e
    # A still image passes (video stream, duration 0) — callers needing a length
    # must treat 0 as "not timed media". A file with neither stream (subtitles or
    # data only) is refused even when it reports a duration.
    if shaped["video"] is None and shaped["audio"] is None:
        raise ToolError("ffprobe found no audio or video stream in the file", status=400)

    out = work_dir / "probe.json"
    out.write_text(json.dumps(shaped))
    video = shaped["video"] or {}
    return {
        "output": "probe.json",
        "metadata": {
            "format": "json",
            "duration_sec": shaped["duration_sec"],
            "has_audio": shaped["has_audio"],
            "has_video": shaped["video"] is not None,
            "width": video.get("width"),
            "height": video.get("height"),
            "fps": video.get("fps"),
            "container_format": shaped["container_format"],
            "duration_max_sec": shaped["duration_max_sec"],
            "video_stream_count": shaped["video_stream_count"],
            "audio_stream_count": shaped["audio_stream_count"],
            "fps_max": shaped["fps_max"],
            "width_max": shaped["width_max"],
            "height_max": shaped["height_max"],
            "pixels_max": shaped["pixels_max"],
            "info": shaped,
        },
    }
