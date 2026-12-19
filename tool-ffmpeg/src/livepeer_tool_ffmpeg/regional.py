"""Frame-mapped retiming and compositing on a fixed base canvas."""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from livepeer_tool_sdk import ToolError, sdk, tool

from .tools import _OVERLAY_BASE_KEYS, _VIDEO_KEYS, _output_metadata, _probe_stream, _require_output

MAX_FRAMES = 360
MAX_SOURCE_FRAMES = 600
MAX_LAYERS = 4
MAX_FEATHER = 64
MAX_EDGE = 1920
MAX_PIXELS = 1920 * 1080
MAX_DECODE_PIXELS = str((MAX_EDGE + 64) ** 2)
MAX_WORK_BYTES = 5 * 1024**3
ENCODE_RESERVE_BYTES = 128 * 1024**2

_URL = {"type": "string", "format": "url"}
_MASK_CHANNEL = {"type": "string", "enum": ["luma", "alpha"], "default": "luma"}
_ANCHORS = {
    "type": "array", "min": 2, "max": MAX_FRAMES,
    "items": {
        "output_frame": {"type": "integer", "min": 0, "max": MAX_FRAMES - 1},
        "source_frame": {"type": "integer", "min": 0, "max": MAX_SOURCE_FRAMES - 1},
    },
}
_TIMING = {
    "easing": {"type": "string", "enum": ["linear", "ease_in_out"], "default": "linear"},
    "interpolation": {"type": "string", "enum": ["nearest", "optical_flow"], "default": "optical_flow"},
}
_OUTPUT = {
    "fps": {"type": "number", "min": 1, "max": 60, "optional": True},
    "total_frames": {"type": "integer", "min": 1, "max": MAX_FRAMES, "optional": True},
}


def _schedule(anchors: list[dict], easing: str) -> tuple[int, list[float]]:
    output = [anchor["output_frame"] for anchor in anchors]
    source = [anchor["source_frame"] for anchor in anchors]
    spans = [end - start for start, end in zip(output, output[1:])]
    if any(span <= 0 for span in spans):
        raise ToolError("time_map output frames must increase strictly", status=400)
    if any(end < start for start, end in zip(source, source[1:])):
        raise ToolError("time_map source frames must be nondecreasing", status=400)

    slopes = [(end - start) / span for start, end, span in zip(source, source[1:], spans)]
    # A monotone cubic has zero velocity at the ends and a shared tangent
    # at internal anchors. A hold also brings the adjacent motion to rest.
    tangents = [0.0]
    for left, right, before, after in zip(slopes, slopes[1:], spans, spans[1:]):
        w_left, w_right = 2 * after + before, after + 2 * before
        tangent = (w_left + w_right) / (w_left / left + w_right / right) if left and right else 0.0
        tangents.append(tangent)
    tangents.append(0.0)

    samples = []
    for index, span in enumerate(spans):
        start, end = source[index:index + 2]
        for step in range(span):
            t = step / span
            if easing == "ease_in_out":
                smooth = t * t * (3 - 2 * t)
                value = start + (end - start) * smooth
                value += span * t * (1 - t) * ((1 - t) * tangents[index] - t * tangents[index + 1])
            else:
                value = start + (end - start) * t
            samples.append(min(end, max(start, value)))
    samples.append(source[-1])
    return output[0], samples


@dataclass(frozen=True)
class _Media:
    path: Path
    width: int
    height: int
    rate: Fraction | None
    profile: dict

    @classmethod
    def open(cls, path: Path, *, matte: bool = False) -> _Media:
        profile = _probe_stream(path, grid=matte)
        width, height = profile.get("width"), profile.get("height")
        if not width or not height:
            raise ToolError("input must have a readable video or matte image stream", status=400)
        if max(width, height) > MAX_EDGE or width * height > MAX_PIXELS:
            raise ToolError("input must fit within 1920x1080 pixels in either orientation", status=400)
        if profile["has_rotation"] or profile["sample_aspect_ratio"] not in (None, "N/A", "0:1", "1:1"):
            raise ToolError("input must use square pixels with rotation already applied", status=400)
        if profile["color_transfer"] in ("smpte2084", "arib-std-b67"):
            raise ToolError("input must use SDR color", status=400)
        return cls(path, width, height, _rate(profile.get("avg_fps")) or _rate(profile.get("fps")), profile)

    @property
    def size(self) -> tuple[int, int]:
        return self.width, self.height


def _rate(value: str | float | None) -> Fraction | None:
    try:
        rate = Fraction(str(value)).limit_denominator(100_100)
    except (ValueError, ZeroDivisionError):
        return None
    return rate if 1 <= rate <= 60 else None


def _same_rate(left: Fraction | None, right: Fraction | None) -> bool:
    return left is not None and right is not None and abs(left - right) <= Fraction(1, 1000)


def _check_base_cadence(base: _Media, fps: Fraction, count: int) -> None:
    # Average and nominal rates can agree even when a clip has irregular
    # timestamps. Verify each output frame's original presentation time.
    try:
        result = subprocess.run(["ffprobe", *sdk.ffprobe_with_protocol_whitelist([
            "-v", "error", "-max_pixels", MAX_DECODE_PIXELS,
            "-select_streams", "v:0", "-read_intervals", f"%+#{count + 32}",
            "-show_entries", "frame=best_effort_timestamp", "-of", "json", str(base.path),
        ])], capture_output=True, text=True, check=True, timeout=30)
        stamps = [int(frame["best_effort_timestamp"]) for frame in json.loads(result.stdout)["frames"][:count]]
        tick = Fraction(base.profile["time_base"])
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        raise ToolError("could not verify base presentation timestamps", status=400) from exc
    if len(stamps) != count or any(
        abs((stamp - stamps[0]) * tick - index / fps) > tick for index, stamp in enumerate(stamps)
    ):
        raise ToolError("base must have constant frame presentation times", status=400)


@dataclass(frozen=True)
class _Frames:
    path: Path
    count: int
    shape: tuple[int, ...]

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, index: int):
        import numpy as np

        if not 0 <= index < self.count:
            raise IndexError(index)
        size = math.prod(self.shape)
        with self.path.open("rb") as stream:
            stream.seek(index * size)
            return np.frombuffer(stream.read(size), dtype=np.uint8).reshape(self.shape)


class _Scratch:
    """Decode bounded windows to disk and read only the frames being sampled."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.bytes = 0
        self.next_input = 0
        self.decoded = {}

    def check_space(self, size: int) -> None:
        if self.bytes + size > MAX_WORK_BYTES:
            raise ToolError("render exceeds the 5 GiB decoded media budget", status=400)
        sdk.require_free_space(self.directory, size + ENCODE_RESERVE_BYTES)

    def decode(self, media: _Media, count: int, channel: str = "rgb"):
        count = 1 if media.profile["is_still"] else count
        key = (media.path, channel)
        previous = self.decoded.get(key)
        if previous is not None and len(previous) >= count:
            return previous

        path = self.directory / f"input-{self.next_input}.raw"
        self.next_input += 1
        channels = 3 if channel == "rgb" else 1
        frame_bytes = media.width * media.height * channels
        self.check_space(count * frame_bytes)
        filters = {
            "rgb": "format=rgb24",
            "luma": "format=gray",
            "alpha": "format=rgba,alphaextract",
        }
        if channel == "alpha" and media.profile.get("vcodec") in ("vp8", "vp9"):
            decoder = ["-c:v", "libvpx-vp9" if media.profile["vcodec"] == "vp9" else "libvpx"]
        else:
            decoder = []
        sdk.run_ffmpeg([
            "-v", "error", "-xerror", "-nostdin", "-filter_threads", "1",
            "-threads", "2", "-max_pixels", MAX_DECODE_PIXELS,
            "-noautorotate", *decoder, "-i", str(media.path), "-map", f"0:{media.profile['video_index']}", "-an",
            "-vf", f"scale={media.width}:{media.height},{filters[channel]}",
            "-fps_mode", "passthrough", "-frames:v", str(count), "-threads", "1",
            "-f", "rawvideo", "-y", str(path),
        ], timeout_s=90)
        size = path.stat().st_size
        if size == 0 or size % frame_bytes:
            raise ToolError("input did not decode into complete frames", status=400)
        self.bytes += size
        shape = (media.height, media.width)
        if channels == 3:
            shape += (3,)
        frames = _Frames(path, size // frame_bytes, shape)
        self.decoded[key] = frames
        return frames


@dataclass
class _Layer:
    start: int
    samples: list[float] | range
    sampler: _Sampler
    feather: int


class _Sampler:
    """Sample one clip and, when present, its source-aligned matte."""

    def __init__(self, frames, matte, interpolation: str):
        self.frames = frames
        self.matte = matte
        self.interpolation = interpolation
        self.pair = None

    def at(self, frame: float):
        left = math.floor(frame)
        fraction = frame - left
        if not fraction or self.interpolation == "nearest":
            index = math.floor(frame + 0.5)
            matte = None if self.matte is None else self.matte[0 if len(self.matte) == 1 else index]
            return self.frames[index], matte

        import cv2
        import numpy as np

        right = left + 1
        if self.pair != left:
            if self.pair is None:
                cv2.setNumThreads(1)
                self.flow = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
                y, x = np.indices(self.frames[left].shape[:2], dtype=np.float32)
                self.grid = np.dstack((x, y))
            first = cv2.cvtColor(self.frames[left], cv2.COLOR_RGB2GRAY)
            second = cv2.cvtColor(self.frames[right], cv2.COLOR_RGB2GRAY)
            try:
                self.forward = self.flow.calc(first, second, None)
                self.backward = self.flow.calc(second, first, None)
            except cv2.error as exc:
                raise ToolError("optical flow could not interpolate the input frames", status=422) from exc
            self.pair = left

        # Approximate the backward sampling coordinates at the requested
        # time. Reuse both coordinate maps for pixels and moving matte.
        left_map = self.grid - fraction * self.forward
        right_map = self.grid - (1 - fraction) * self.backward

        def interpolate(frames):
            a = cv2.remap(frames[left], left_map, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            b = cv2.remap(frames[right], right_map, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            return cv2.addWeighted(a, 1 - fraction, b, fraction, 0)

        alpha = None
        if self.matte is not None:
            alpha = self.matte[0] if len(self.matte) == 1 else interpolate(self.matte)
        return interpolate(self.frames), alpha


def _render_layers(base, layers: list[_Layer], protection, dst: Path) -> None:
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    with dst.open("wb") as stream:
        for index, original in enumerate(base):
            image = original
            for layer in layers:
                offset = index - layer.start
                if offset < 0 or offset >= len(layer.samples):
                    continue
                pixels, mask = layer.sampler.at(layer.samples[offset])
                if layer.feather:
                    kernel = 2 * layer.feather + 1
                    mask = cv2.GaussianBlur(
                        mask, (kernel, kernel), layer.feather / 3, borderType=cv2.BORDER_REPLICATE,
                    )
                alpha = mask.astype(np.float32) * (1 / 255)
                coverage = alpha[..., None]
                image = np.rint(image + coverage * (pixels.astype(np.float32) - image)).astype(np.uint8)
            if protection is not None and image is not original:
                protected = protection[0 if len(protection) == 1 else index]
                alpha = protected[..., None].astype(np.float32) * (1 / 255)
                image = np.rint(image + alpha * (original.astype(np.float32) - image)).astype(np.uint8)
            stream.write(image.tobytes())


def _encode(
    raw: Path, out: Path, size: tuple[int, int], fps: Fraction, count: int, base: _Media | None = None,
) -> None:
    sdk.require_free_space(raw.parent, ENCODE_RESERVE_BYTES)
    args = [
        "-v", "error", "-nostdin", "-filter_threads", "1", "-protocol_whitelist", "file",
        "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{size[0]}x{size[1]}",
        "-framerate", str(fps), "-i", str(raw),
    ]
    if base is not None and base.profile["has_audio"]:
        start = base.profile["video_start"] - base.profile["container_start"]
        args += [
            "-protocol_whitelist", sdk.FFMPEG_PROTOCOL_WHITELIST,
            "-itsoffset", str(-start), "-i", str(base.path),
            "-map", "0:v:0", "-map", "1:a:0", "-af", "atrim=start=0", "-c:a", "aac", "-b:a", "192k",
        ]
    else:
        args += ["-map", "0:v:0", "-an"]
    sdk.run_ffmpeg([
        *args, "-t", f"{float(count / fps):.9f}", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "18", "-threads", "2", "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-movflags", "+faststart", "-y", str(out),
    ], timeout_s=120)


def _check_canvas(media: _Media) -> None:
    if any(dim % 2 for dim in media.size):
        raise ToolError("output canvas must have even dimensions for MP4", status=400)


def _check_frames(frames, count: int, label: str) -> None:
    if len(frames) < count:
        raise ToolError(f"{label} needs {count} frames but has {len(frames)}", status=400)


def _matte(scratch: _Scratch, media: _Media, reference: _Media, count: int, channel: str):
    if media.size != reference.size:
        raise ToolError("matte dimensions must match its video", status=400)
    if not media.profile["is_still"] and not _same_rate(media.rate, reference.rate):
        raise ToolError("moving matte frame rate must match its video", status=400)
    pixel_format = media.profile["pix_fmt"] or ""
    has_alpha = media.profile["alpha_mode"] == "1" or pixel_format.startswith((
        "argb", "abgr", "rgba", "bgra", "yuva", "gbrap", "ya", "pal8", "ayuv", "vuya",
    ))
    if channel == "alpha" and not has_alpha:
        raise ToolError("matte does not carry alpha; use mask channel luma for grayscale media", status=400)
    frames = scratch.decode(media, count, channel)
    if not media.profile["is_still"]:
        _check_frames(frames, count, "moving matte")
    return frames


def _fetch(urls: list[str], work_dir: Path) -> dict[str, Path]:
    urls = list(dict.fromkeys(urls))
    paths = sdk.fetch_inputs(
        urls, work_dir, max_bytes=64 * 1024**2, max_total_bytes=256 * 1024**2,
        min_free_bytes=ENCODE_RESERVE_BYTES,
    )
    return dict(zip(urls, paths))


@tool(
    "ffmpeg-masked-composite",
    media_inputs=(_OVERLAY_BASE_KEYS,),
    schema={
        "base_url": _URL,
        "layers": {
            "type": "array", "min": 1, "max": MAX_LAYERS,
            "items": {
                "source_url": {**_URL, "required": True},
                "mask_url": {**_URL, "required": True},
                "mask_channel": _MASK_CHANNEL,
                "feather_px": {"type": "integer", "min": 0, "max": MAX_FEATHER, "default": 0},
                "time_map": {**_ANCHORS, "optional": True},
                **_TIMING,
            },
        },
        "protection_mask_url": _URL,
        "protection_mask_channel": _MASK_CHANNEL,
        **_OUTPUT,
    },
    description="Composite ordered, feathered matte layers with optional independent frame maps onto a base video.",
)
def ffmpeg_masked_composite(params: dict, work_dir: Path, auth: dict) -> dict:
    base_url = sdk.resolve_media_input(params, keys=_OVERLAY_BASE_KEYS, label="a base clip URL")
    layers = params["layers"]
    maps = [
        _schedule(layer["time_map"], layer.get("easing", "linear")) if "time_map" in layer else None
        for layer in layers
    ]
    protection_url = params.get("protection_mask_url")
    urls = [base_url, *(layer[key] for layer in layers for key in ("source_url", "mask_url"))]
    if protection_url is not None:
        urls.append(protection_url)
    paths = _fetch(urls, work_dir)
    base = _Media.open(paths[base_url])
    _check_canvas(base)
    fps = base.rate
    if not _same_rate(fps, _rate(base.profile["fps"])):
        raise ToolError("base must use a constant frame rate from 1 to 60 fps", status=400)
    if "fps" in params and not _same_rate(fps, _rate(params["fps"])):
        raise ToolError("fps must match the base cadence", status=400)

    count = params.get("total_frames")
    out = work_dir / "out.mp4"
    with TemporaryDirectory(dir=work_dir) as directory:
        scratch = _Scratch(Path(directory))
        original = scratch.decode(base, count or MAX_FRAMES + 1)
        count = len(original) if count is None else count
        if count > MAX_FRAMES:
            raise ToolError(f"set total_frames to trim a base longer than {MAX_FRAMES} frames", status=400)
        _check_frames(original, count, "base")
        _check_base_cadence(base, fps, count)
        renders = []
        for layer, mapping in zip(layers, maps):
            start, samples = mapping if mapping is not None else (0, range(count))
            if start + len(samples) > count:
                raise ToolError("layer time_map exceeds the output frame count", status=400)
            source = _Media.open(paths[layer["source_url"]])
            if source.size != base.size:
                raise ToolError("layer source dimensions must match the base canvas", status=400)
            if mapping is None and not _same_rate(fps, source.rate):
                raise ToolError("a layer without time_map must match the base cadence", status=400)
            needed = math.ceil(samples[-1]) + 1
            pixels = scratch.decode(source, needed)
            _check_frames(pixels, needed, "layer source")
            mask = _Media.open(paths[layer["mask_url"]], matte=True)
            matte = _matte(scratch, mask, source, needed, layer.get("mask_channel", "luma"))
            sampler = _Sampler(pixels, matte, layer.get("interpolation", "optical_flow"))
            renders.append(_Layer(start, samples, sampler, layer.get("feather_px", 0)))

        protection = None
        if protection_url is not None:
            mask = _Media.open(paths[protection_url], matte=True)
            protection = _matte(scratch, mask, base, count, params.get("protection_mask_channel", "luma"))
        raw = scratch.directory / "output.raw"
        scratch.check_space(count * base.width * base.height * 3)
        _render_layers(original, renders, protection, raw)
        _encode(raw, out, base.size, fps, count, base)

    _require_output(out, "ffmpeg-masked-composite")
    return {"output": out.name, "metadata": _output_metadata(
        out, format="mp4", fps=float(fps), total_frames=count, layer_count=len(layers),
    )}


@tool(
    "ffmpeg-retime",
    media_inputs=(_VIDEO_KEYS,),
    schema={
        "source_url": _URL,
        "time_map": _ANCHORS,
        **_TIMING,
        **_OUTPUT,
    },
    description="Retime a whole video with frame anchors, easing and optical flow. Returns video-only MP4.",
)
def ffmpeg_retime(params: dict, work_dir: Path, auth: dict) -> dict:
    url = sdk.resolve_media_input(params, keys=_VIDEO_KEYS, label="a source clip URL")
    start, samples = _schedule(params["time_map"], params.get("easing", "linear"))
    count = params.get("total_frames", len(samples))
    if start or count != len(samples):
        raise ToolError("time_map must span output frames 0 through total_frames - 1", status=400)
    source = _Media.open(_fetch([url], work_dir)[url])
    _check_canvas(source)
    fps = _rate(params["fps"]) if "fps" in params else source.rate
    if fps is None:
        raise ToolError("set an output fps from 1 to 60", status=400)
    out = work_dir / "out.mp4"
    with TemporaryDirectory(dir=work_dir) as directory:
        scratch = _Scratch(Path(directory))
        needed = math.ceil(samples[-1]) + 1
        frames = scratch.decode(source, needed)
        _check_frames(frames, needed, "source")
        scratch.check_space(count * source.width * source.height * 3)
        sampler = _Sampler(frames, None, params.get("interpolation", "optical_flow"))
        raw = scratch.directory / "output.raw"
        with raw.open("wb") as stream:
            for frame in samples:
                pixels, _ = sampler.at(frame)
                stream.write(pixels.tobytes())
        _encode(raw, out, source.size, fps, count)

    _require_output(out, "ffmpeg-retime")
    return {"output": out.name, "metadata": _output_metadata(
        out, format="mp4", fps=float(fps), total_frames=count,
    )}
