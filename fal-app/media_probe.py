"""Read an input file's length before routing a job priced by it (LPA-819 phase 2).

Some fal models bill by the length of an input (lip sync, translation, background removal: seconds of the input
video or audio) or the size of an input image (megapixels). sdk-service reads that from the file's header, through
net_guard (public hosts only, every redirect hop checked), reading at most a few megabytes, before it picks the app
whose price covers the job.

Every reader answers a number or None. None means UNKNOWN, never zero: the caller then prices the job at the
largest size allowed, or refuses it. A reader never guesses a length it cannot prove from the header: an MP3
without a frame count, a stream WAV, an MP4 whose header is out of reach all answer None.

Formats: MP4/MOV/M4A (the longest of the movie header and every track's tkhd and mdhd), WAV (fmt + data), MP3
(Xing/Info/VBRI frame count) for seconds; any image Pillow reads for megapixels.
"""

from __future__ import annotations

import io
import struct
import time
from typing import Callable

import net_guard

HEAD_BYTES = 4 * 1024 * 1024  # what one read fetches: enough for the header of every format above
MAX_READS = 3  # an MP4 whose moov is at the end takes a second read (at most one more for a large mdat walk)
TIMEOUT_S = 10.0

Fetch = Callable[[str, int, int], "tuple[bytes, int | None]"]


CHUNK_BYTES = 64 * 1024


def fetch_range(url: str, start: int, length: int, timeout: float = TIMEOUT_S) -> tuple[bytes, int | None]:
    """(bytes from `start`, the file's total size when the server says it), through net_guard. A server that
    ignores the Range header sends the file from the start: then only a read from 0 is usable."""
    r = net_guard.open_public_url(url, timeout=timeout, headers={"Range": f"bytes={start}-{start + length - 1}"})
    with r:
        status = getattr(r, "status", 200)
        total = None
        content_range = r.headers.get("Content-Range") or ""
        if "/" in content_range and content_range.rsplit("/", 1)[1].strip().isdigit():
            total = int(content_range.rsplit("/", 1)[1])
        elif status == 200 and (r.headers.get("Content-Length") or "").isdigit():
            total = int(r.headers["Content-Length"])
        if status == 200 and start > 0:
            raise ValueError("the server ignored the Range header")
        # Read in chunks against one wall-clock budget: the socket timeout only bounds each recv, so a server that
        # drips a byte at a time could otherwise hold this probe thread far past the job's probe budget.
        stop_at = time.monotonic() + timeout
        chunks, got = [], 0
        while got < length:
            if time.monotonic() > stop_at:
                raise TimeoutError("probe read exceeded its budget")
            chunk = r.read(min(CHUNK_BYTES, length - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks), total


# --- seconds ------------------------------------------------------------------------------------------------


def _mvhd_seconds(box: bytes) -> float | None:
    """Duration from an mvhd box body (after the 8-byte header)."""
    if len(box) < 4:
        return None
    version = box[0]
    try:
        if version == 1:
            timescale, duration = struct.unpack(">IQ", box[20:32])
        else:
            timescale, duration = struct.unpack(">II", box[12:20])
    except struct.error:
        return None
    if not timescale or duration in (0, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return None
    return duration / timescale


def _mvhd_timescale(box: bytes) -> int | None:
    """The movie timescale from an mvhd box body (tkhd durations are in it)."""
    try:
        return struct.unpack(">I", box[20:24] if box[:1] == b"\x01" else box[12:16])[0] or None
    except struct.error:
        return None


def _tkhd_seconds(box: bytes, timescale: int | None) -> float | None:
    """A track's duration from its tkhd box body, in the movie timescale (edit lists included)."""
    if not timescale or len(box) < 4:
        return None
    try:
        duration = struct.unpack(">Q", box[28:36])[0] if box[0] == 1 else struct.unpack(">I", box[20:24])[0]
    except struct.error:
        return None
    if duration in (0, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return None
    return duration / timescale


def _moov_seconds(data: bytes, start: int, end: int) -> float | None:
    """The longest of the movie header's duration and every track's (tkhd, and mdhd: the media's own length, which
    fal bills a video by: frames / fps). A file whose header says less than a track holds is never sized short
    (LPA-819 rule 2: no host paid less than fal's bill). None without a readable mvhd."""
    movie, timescale, tracks = None, None, []
    for sub, body, body_end, _ in _boxes(data, start, end):
        if sub == b"mvhd":
            movie = _mvhd_seconds(data[body:body_end])
            timescale = _mvhd_timescale(data[body:body_end])
        elif sub == b"trak":
            for kind, tbody, tend, _ in _boxes(data, body, body_end):
                if kind == b"tkhd":
                    tracks.append(("tkhd", data[tbody:tend]))
                elif kind == b"mdia":
                    for media, mbody, mend, _ in _boxes(data, tbody, tend):
                        if media == b"mdhd":
                            tracks.append(("mdhd", data[mbody:mend]))
    if movie is None:
        return None
    lengths = [movie]
    for kind, box in tracks:
        length = _tkhd_seconds(box, timescale) if kind == "tkhd" else _mvhd_seconds(box)  # mdhd: mvhd's layout
        if length is not None:
            lengths.append(length)
    return max(lengths)


def _boxes(data: bytes, start: int = 0, end: int | None = None):
    """(type, body start, body end, box end) of each box in data[start:end]; stops at a truncated box."""
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header:
            return
        yield kind, pos + header, pos + size, pos + size
        pos += size


def _mp4_seconds(url: str, head: bytes, total: int | None, fetch: Fetch) -> float | None:
    """Walk the top-level boxes to moov, reading on from where a box ends past the bytes in hand."""
    data, base, reads, pos = head, 0, 1, 0  # data holds the file from byte `base`; pos is the next box
    while True:
        if total is not None and pos >= total:
            return None
        rel = pos - base
        if rel < 0 or rel + 16 > len(data):
            if reads >= MAX_READS:
                return None
            data, _ = fetch(url, pos, HEAD_BYTES)
            base, rel, reads = pos, 0, reads + 1
            if len(data) < 8:
                return None
        size, kind = struct.unpack(">I4s", data[rel:rel + 8])
        header = 8
        if size == 1:
            size, header = struct.unpack(">Q", data[rel + 8:rel + 16])[0], 16
        elif size == 0:
            if kind != b"moov" or (total is not None and base + len(data) < total):
                return None  # a moov to the end of a file not all in hand: a track may be out of reach
            size = len(data) - rel
        if size < header:
            return None
        if kind == b"moov":
            if rel + size > len(data):
                if reads >= MAX_READS:
                    return None
                data, _ = fetch(url, pos, min(size, HEAD_BYTES))
                base, rel, reads = pos, 0, reads + 1
            if rel + size > len(data):
                return None  # every track must be read: a moov larger than one read is unknown, never sized short
            return _moov_seconds(data, rel + header, rel + size)
        pos += size


def _wav_seconds(head: bytes) -> float | None:
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, byte_rate = 12, None
    while pos + 8 <= len(head):
        kind, size = struct.unpack("<4sI", head[pos:pos + 8])
        if kind == b"fmt " and pos + 20 <= len(head):
            byte_rate = struct.unpack("<I", head[pos + 16:pos + 20])[0]
        if kind == b"data":
            if not byte_rate or size in (0, 0xFFFFFFFF):
                return None
            return size / byte_rate
        pos += 8 + size + (size & 1)
    return None


_MP3_RATES = {  # MPEG version bits -> sample rates
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}


def _mp3_seconds(head: bytes) -> float | None:
    pos = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        size = head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]
        pos = 10 + size
    if pos + 4 > len(head) or head[pos] != 0xFF or head[pos + 1] & 0xE0 != 0xE0:
        return None
    version = (head[pos + 1] >> 3) & 3
    layer = (head[pos + 1] >> 1) & 3
    rate_index = (head[pos + 2] >> 2) & 3
    if version not in _MP3_RATES or rate_index == 3 or layer != 1:  # Layer III only
        return None
    sample_rate = _MP3_RATES[version][rate_index]
    samples = 1152 if version == 3 else 576
    frame = head[pos:pos + 200]
    for tag in (b"Xing", b"Info"):
        i = frame.find(tag)
        if i >= 0 and len(frame) >= i + 12:
            flags = struct.unpack(">I", frame[i + 4:i + 8])[0]
            if flags & 1:
                frames = struct.unpack(">I", frame[i + 8:i + 12])[0]
                return frames * samples / sample_rate if frames else None
    i = frame.find(b"VBRI")
    if i >= 0 and len(frame) >= i + 18:
        frames = struct.unpack(">I", frame[i + 14:i + 18])[0]
        return frames * samples / sample_rate if frames else None
    return None  # a constant-bitrate guess could be short: unknown


def seconds(url: str, fetch: Fetch = fetch_range) -> float | None:
    """The length in seconds of the audio or video at `url`, or None when it cannot be proven."""
    head, total = fetch(url, 0, HEAD_BYTES)
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return _mp4_seconds(url, head, total, fetch)
    if head[:4] == b"RIFF":
        return _wav_seconds(head)
    return _mp3_seconds(head)


# --- megapixels ---------------------------------------------------------------------------------------------


def megapixels(url: str, fetch: Fetch = fetch_range) -> float | None:
    """The size of the image at `url` in megapixels (1024 x 1024 = 1), or None when it cannot be read."""
    from PIL import Image

    head, _ = fetch(url, 0, HEAD_BYTES)
    try:
        with Image.open(io.BytesIO(head)) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - an unreadable header is an unknown size
        return None
    if width <= 0 or height <= 0:
        return None
    return width * height / 1_048_576


def measure(url: str, unit: str, fetch: Fetch = fetch_range) -> float | None:
    """The length of one input in `unit` ("seconds" or "megapixels"), or None (unknown). Never raises."""
    try:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        value = seconds(url, fetch) if unit == "seconds" else megapixels(url, fetch) if unit == "megapixels" else None
    except Exception:  # noqa: BLE001 - a failed probe is an unknown size, never a failed job by itself
        return None
    return value if value is not None and value > 0 else None


__all__ = ["measure", "seconds", "megapixels", "fetch_range"]
