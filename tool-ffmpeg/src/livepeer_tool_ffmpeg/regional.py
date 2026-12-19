"""Frame-mapped retiming and compositing on a fixed base canvas."""

from __future__ import annotations

import json
import math
import os
import select
import struct
import subprocess
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from livepeer_tool_sdk import ToolError, sdk, tool

from .tools import _OVERLAY_BASE_KEYS, _VIDEO_KEYS, _artifact_limit, _output_metadata, _probe_stream

MAX_FRAMES = 360
MAX_SOURCE_FRAMES = 600
MAX_LAYERS = 4
MAX_FEATHER = 64
MAX_EDGE = 1920
MAX_PIXELS = 1920 * 1080
MAX_DECODE_PIXELS = str((1920 + 64) * (1080 + 64))
MAX_DOWNLOAD_BYTES = 120 * 1024**2  # Two renders plus capped artifacts fit managed scratch.
PIPE_TIMEOUT_S = 30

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
        profile = _probe_stream(path, grid=matte, include_cover=False)
        width, height = profile.get("width"), profile.get("height")
        if not width or not height:
            raise ToolError("input must have a readable video or matte image stream", status=400)
        if max(width, height) > MAX_EDGE or width * height > MAX_PIXELS:
            raise ToolError("input must fit within 1920x1080 pixels in either orientation", status=400)
        if width % 2 or height % 2:
            raise ToolError("output canvas must have even dimensions for MP4", status=400)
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


def _off_timeline(error: Fraction, rounding: Fraction, spacing: Fraction) -> bool:
    return error > rounding or 2 * error >= spacing


_TimelineCache = dict[tuple[Path, int | str], tuple[list[Fraction], Fraction]]


def _timeline(media: _Media, limit: int, cache: _TimelineCache) -> tuple[list[Fraction], Fraction]:
    key = media.path, media.profile["video_index"]
    if key in cache and len(cache[key][0]) >= limit:
        timeline, tick = cache[key]
        return timeline[:limit], tick
    try:
        result = subprocess.run(["ffprobe", *sdk.ffprobe_with_protocol_whitelist([
            "-v", "error", "-max_pixels", MAX_DECODE_PIXELS,
            "-select_streams", str(media.profile["video_index"]), "-read_intervals", f"%+#{limit + 32}",
            "-show_entries", "frame=best_effort_timestamp", "-of", "json", str(media.path),
        ])], capture_output=True, text=True, check=True, timeout=30)
        stamps = [int(frame["best_effort_timestamp"]) for frame in json.loads(result.stdout)["frames"][:limit]]
        tick = Fraction(media.profile["time_base"])
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        raise ToolError("could not verify video presentation timestamps", status=400) from exc
    timeline = [(stamp - stamps[0]) * tick for stamp in stamps]
    cache[key] = timeline, tick
    return timeline, tick


def _check_cadence(media: _Media, fps: Fraction, requested: int | None, label: str, cache: _TimelineCache) -> int:
    timeline, tick = _timeline(media, requested or MAX_FRAMES + 1, cache)
    count = len(timeline)
    if not count or (requested is not None and count != requested):
        raise ToolError(f"{label} has fewer frames than the requested output", status=400)
    if count > MAX_FRAMES:
        raise ToolError(f"set total_frames to trim a base longer than {MAX_FRAMES} frames", status=400)
    if any(_off_timeline(abs(time - index / fps), tick, 1 / fps) for index, time in enumerate(timeline)) or any(
        after <= before for before, after in zip(timeline, timeline[1:])
    ):
        raise ToolError(f"{label} must match the base frame cadence", status=400)
    return count


@contextmanager
def _ffmpeg(args: list[str], *, reading: bool):
    cmd = ["ffmpeg", "-v", "error", *sdk.with_protocol_whitelist(args)]
    with subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL if reading else subprocess.PIPE,
        stdout=subprocess.PIPE if reading else subprocess.DEVNULL, bufsize=0,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            if process.stdin is not None:
                with suppress(BrokenPipeError):
                    process.stdin.close()


def _transfer(stream, frame, *, writing: bool = False) -> bool:
    fd = stream.fileno()
    os.set_blocking(fd, False)
    poller = select.poll()
    poller.register(fd, select.POLLOUT if writing else select.POLLIN)
    data = memoryview(frame).cast("B")
    deadline = time.monotonic() + PIPE_TIMEOUT_S
    while data:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or not poller.poll(remaining):
            raise ToolError("FFmpeg timed out transferring a video frame", status=504)
        try:
            transferred = os.write(fd, data) if writing else os.readv(fd, [data])
        except BlockingIOError:
            continue
        if not transferred:
            return False
        data = data[transferred:]
    return True


class _Frames:
    """Keep only the current frame and its predecessor for forward sampling."""

    def __init__(self, process, count: int, shape: tuple[int, ...]):
        self.process = process
        self.count = count
        self.shape = shape
        self.size = math.prod(shape)
        self.index = -1
        self.current = None
        self.previous = None

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, index: int):
        import numpy as np

        if not 0 <= index < self.count:
            raise IndexError(index)
        if self.index >= 1 and index == self.index - 1:
            return self.previous
        if index < self.index:
            raise RuntimeError("frame sampler must advance monotonically")
        while self.index < index:
            frame = bytearray(self.size)
            if not _transfer(self.process.stdout, frame):
                raise ToolError(f"input did not decode through frame {index}", status=400)
            self.previous = self.current
            self.current = np.frombuffer(frame, dtype=np.uint8).reshape(self.shape)
            self.index += 1
            if self.index == self.count - 1:
                try:
                    if self.process.wait(timeout=PIPE_TIMEOUT_S):
                        raise ToolError("FFmpeg could not finish decoding the input", status=400)
                except subprocess.TimeoutExpired as exc:
                    raise ToolError("FFmpeg timed out finalizing the input", status=504) from exc
        return self.current


def _decode(stack: ExitStack, media: _Media, count: int, channel: str = "rgb") -> _Frames:
    scale = f"scale={media.width}:{media.height}"
    if channel == "rgb":
        pixel_filter, shape = "format=rgb24", (media.height, media.width, 3)
        if media.profile["color_space"] in (None, "unknown", "unspecified") and max(media.size) >= 1280:
            scale += ":in_color_matrix=bt709"
    else:
        pixel_filter = "format=rgba,alphaextract" if channel == "alpha" else "format=gray"
        shape = media.height, media.width
    decoder = []
    if channel == "alpha" and media.profile["vcodec"] in ("vp8", "vp9"):
        decoder = ["-c:v", {"vp8": "libvpx", "vp9": "libvpx-vp9"}[media.profile["vcodec"]]]
    process = stack.enter_context(_ffmpeg([
        "-xerror", "-filter_threads", "1", "-threads", "1", "-max_pixels", MAX_DECODE_PIXELS,
        "-noautorotate", *decoder, "-i", str(media.path), "-map", f"0:{media.profile['video_index']}", "-an",
        "-vf", f"{scale},{pixel_filter}", "-fps_mode", "passthrough",
        "-frames:v", str(count), "-threads", "1", "-f", "rawvideo", "pipe:1",
    ], reading=True))
    return _Frames(process, count, shape)


@dataclass
class _Layer:
    start: int
    samples: list[float] | range
    sampler: _Sampler
    feather: int


class _Sampler:
    """Sample one clip and, when present, its source-aligned matte."""

    def __init__(self, frames, matte, interpolation: str, flow_state: dict | None = None):
        self.frames = frames
        self.matte = matte
        self.interpolation = interpolation
        self.pair = None
        self.flow_state = {} if flow_state is None else flow_state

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
            if not self.flow_state:
                cv2.setNumThreads(1)
                y, x = np.indices(self.frames[left].shape[:2], dtype=np.float32)
                self.flow_state.update(engine=cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST),
                                       grid=np.dstack((x, y)))
            flow = self.flow_state["engine"]
            first = cv2.cvtColor(self.frames[left], cv2.COLOR_RGB2GRAY)
            second = cv2.cvtColor(self.frames[right], cv2.COLOR_RGB2GRAY)
            try:
                self.forward = flow.calc(first, second, None)
                self.backward = flow.calc(second, first, None)
            except cv2.error as exc:
                raise ToolError("optical flow could not interpolate the input frames", status=422) from exc
            self.pair = left

        # Approximate the backward sampling coordinates at the requested
        # time. Reuse both coordinate maps for pixels and moving matte.
        grid = self.flow_state["grid"]
        left_map = grid - fraction * self.forward
        right_map = grid - (1 - fraction) * self.backward

        def interpolate(frames):
            a = cv2.remap(frames[left], left_map, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            b = cv2.remap(frames[right], right_map, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            return cv2.addWeighted(a, 1 - fraction, b, fraction, 0)

        alpha = None
        if self.matte is not None:
            alpha = self.matte[0] if len(self.matte) == 1 else interpolate(self.matte)
        return interpolate(self.frames), alpha


def _render_layers(base, layers: list[_Layer], protection):
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    for index, original in enumerate(base):
        image = original
        for layer in layers:
            offset = index - layer.start
            if not 0 <= offset < len(layer.samples):
                continue
            pixels, mask = layer.sampler.at(layer.samples[offset])
            if layer.feather:
                kernel = 2 * layer.feather + 1
                mask = cv2.GaussianBlur(
                    mask, (kernel, kernel), layer.feather / 3, borderType=cv2.BORDER_REPLICATE,
                )
            coverage = mask[..., None].astype(np.float32) * (1 / 255)
            image = np.rint(image + coverage * (pixels.astype(np.float32) - image)).astype(np.uint8)
        if protection is not None and image is not original:
            protected = protection[0 if len(protection) == 1 else index]
            alpha = protected[..., None].astype(np.float32) * (1 / 255)
            image = np.rint(image + alpha * (original.astype(np.float32) - image)).astype(np.uint8)
        yield image


def _encode(
    frames, out: Path, size: tuple[int, int], fps: Fraction, count: int, base: _Media | None = None, **metadata,
) -> dict:
    max_bytes = _artifact_limit()
    sdk.require_free_space(out.parent, _scratch_reserve())
    args = [
        "-filter_threads", "1", "-protocol_whitelist", "pipe",
        "-thread_queue_size", "1", "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{size[0]}x{size[1]}",
        "-framerate", str(fps), "-i", "pipe:0",
    ]
    if base is not None and base.profile["has_audio"]:
        start = base.profile["video_start"] - base.profile["container_start"]
        args += [
            "-protocol_whitelist", sdk.FFMPEG_PROTOCOL_WHITELIST,
            "-thread_queue_size", "1", "-threads", "1", "-itsoffset", str(-start), "-i", str(base.path),
            "-map", "0:v:0", "-map", "1:a:0", "-af", "atrim=start=0", "-c:a", "aac", "-b:a", "192k",
        ]
    else:
        args += ["-map", "0:v:0", "-an"]
    args += [
        "-t", f"{float(count / fps):.9f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-tune", "zerolatency", "-threads", "1", "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-movflags", "+faststart",
        "-fs", str(max_bytes + 1), "-y", str(out),
    ]
    try:
        with _ffmpeg(args, reading=False) as process:
            try:
                for image in frames:
                    if not _transfer(process.stdin, image, writing=True):
                        break
                process.stdin.close()
            except BrokenPipeError:
                # FFmpeg may close the input after reaching the file limit.
                # Check the encoded frame count before accepting the artifact.
                pass
            if process.wait(timeout=120):
                raise ToolError("FFmpeg could not encode the rendered frames", status=502)
    except subprocess.TimeoutExpired as exc:
        raise ToolError("FFmpeg timed out finalizing the render", status=502) from exc

    if out.exists() and out.stat().st_size > max_bytes:
        raise ToolError(f"render exceeds the {max_bytes} byte output limit", status=413)
    if _probe_stream(out).get("video_frames") != count:
        raise ToolError("render ended before the requested frame count at the output limit", status=413)
    return {"output": out.name, "metadata": _output_metadata(out, format="mp4", fps=float(fps),
                                                           total_frames=count, **metadata)}


def _png_palette_has_alpha(path: Path) -> bool:
    with path.open("rb") as png:
        if png.read(8) != b"\x89PNG\r\n\x1a\n":
            return False
        while len(header := png.read(8)) == 8:
            size, tag = struct.unpack(">I4s", header)
            if tag == b"tRNS":
                return size > 0
            if tag in (b"IDAT", b"IEND"):
                break
            png.seek(size + 4, 1)
    return False


def _matte(stack: ExitStack, media: _Media, reference: _Media, count: int, channel: str, cache: _TimelineCache):
    if media.size != reference.size:
        raise ToolError("matte dimensions must match its video", status=400)
    still = media.profile["is_still"]
    if not still:
        times, tick = _timeline(media, count, cache)
        expected, ref_tick = _timeline(reference, count, cache)
        if len(times) != count or len(expected) != count or any(
            actual <= previous or _off_timeline(abs(actual - target), tick + ref_tick, target - prior_target)
            for previous, actual, prior_target, target in zip(times, times[1:], expected, expected[1:])
        ):
            raise ToolError("moving matte presentation times must match its video", status=400)
    pixel_format = media.profile["pix_fmt"] or ""
    has_alpha = media.profile["alpha_mode"] == "1" or pixel_format.startswith((
        "argb", "abgr", "rgba", "bgra", "yuva", "gbrap", "ya", "ayuv", "vuya",
    ))
    if channel == "alpha" and not (has_alpha or pixel_format == "pal8" and _png_palette_has_alpha(media.path)):
        raise ToolError("matte does not carry alpha; use mask channel luma for grayscale media", status=400)
    return _decode(stack, media, 1 if still else count, channel)


def _scratch_reserve() -> int:
    # Include pessimistic reservations for other active encoders. Existing
    # artifacts are already reflected in the free space on the shared volume.
    return _artifact_limit() * int(os.environ.get("LIVEPEER_TOOL_SCRATCH_SLOTS", "1"))


def _fetch(stack: ExitStack, urls: list[str], work_dir: Path) -> dict[str, Path]:
    urls = list(dict.fromkeys(urls))
    paths = sdk.fetch_inputs(
        urls, Path(stack.enter_context(TemporaryDirectory(dir=work_dir))),
        max_bytes=64 * 1024**2, max_total_bytes=MAX_DOWNLOAD_BYTES,
        min_free_bytes=_scratch_reserve(),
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
    requested = params.get("total_frames")
    if requested is not None and any(mapping[0] + len(mapping[1]) > requested for mapping in maps if mapping):
        raise ToolError("layer time_map exceeds the output frame count", status=400)
    protection_url = params.get("protection_mask_url")
    urls = [base_url, *(layer[key] for layer in layers for key in ("source_url", "mask_url"))]
    if protection_url is not None:
        urls.append(protection_url)
    out = work_dir / "out.mp4"
    flow_state = {}
    timelines: _TimelineCache = {}
    with ExitStack() as stack:
        paths = _fetch(stack, urls, work_dir)
        base = _Media.open(paths[base_url])
        fps = _rate(base.profile["fps"]) or base.rate
        if fps is None:
            raise ToolError("base must use a constant frame rate from 1 to 60 fps", status=400)
        if "fps" in params and not _same_rate(fps, _rate(params["fps"])):
            raise ToolError("fps must match the base cadence", status=400)
        count = _check_cadence(base, fps, requested, "base", timelines)
        original = _decode(stack, base, count)
        renders = []
        for layer, mapping in zip(layers, maps):
            start, samples = mapping if mapping is not None else (0, range(count))
            if start + len(samples) > count:
                raise ToolError("layer time_map exceeds the output frame count", status=400)
            source = _Media.open(paths[layer["source_url"]])
            if source.size != base.size:
                raise ToolError("layer source dimensions must match the base canvas", status=400)
            if mapping is None:
                _check_cadence(source, fps, count, "layer without time_map", timelines)
            needed = math.ceil(samples[-1]) + 1
            pixels = _decode(stack, source, needed)
            mask = _Media.open(paths[layer["mask_url"]], matte=True)
            matte = _matte(stack, mask, source, needed, layer.get("mask_channel", "luma"), timelines)
            sampler = _Sampler(pixels, matte, layer.get("interpolation", "optical_flow"), flow_state)
            renders.append(_Layer(start, samples, sampler, layer.get("feather_px", 0)))

        protection = None
        if protection_url is not None:
            mask = _Media.open(paths[protection_url], matte=True)
            protection = _matte(stack, mask, base, count, params.get("protection_mask_channel", "luma"), timelines)
        return _encode(_render_layers(original, renders, protection), out, base.size, fps, count, base,
                       layer_count=len(layers))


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
    out = work_dir / "out.mp4"
    with ExitStack() as stack:
        source = _Media.open(_fetch(stack, [url], work_dir)[url])
        fps = _rate(params["fps"]) if "fps" in params else source.rate
        if fps is None:
            raise ToolError("set an output fps from 1 to 60", status=400)
        frames = _decode(stack, source, math.ceil(samples[-1]) + 1)
        sampler = _Sampler(frames, None, params.get("interpolation", "optical_flow"))
        return _encode((sampler.at(frame)[0] for frame in samples), out, source.size, fps, count)
