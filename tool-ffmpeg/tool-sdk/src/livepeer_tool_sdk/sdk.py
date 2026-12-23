"""sdk — runtime helpers for tool authors.

Imported as ``from livepeer_tool_sdk import sdk`` and called inside the
tool handler. Wraps the boilerplate that every tool needs:

  - ``fetch_inputs`` — download URL inputs into ``work_dir/inputs/`` with
    SSRF guards, size limits, and content-type sanity. Returns paths.
  - ``validate_url`` — check current DNS answers for an HTTPS URL.
    ``fetch_inputs`` also pins validated addresses at connection time.
  - ``run_ffmpeg`` — subprocess wrapper that forwards stderr verbatim
    to a friendly ``ToolError`` if ffmpeg exits non-zero. Tools must
    pin to whatever ffmpeg the container provides; the adapter doesn't
    care.
  - ``flat_concat_args`` — convenience builder for the most common
    ffmpeg-concat invocation. Used by the canonical tool-ffmpeg
    container, exposed here so other tools can reuse the pattern.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import http.client
import ipaddress
import logging
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import uuid
from functools import partial
from pathlib import Path
from typing import Iterable

import urllib.request

from .errors import ToolError

# Maximum size we'll fetch from a remote URL, in bytes. 500 MB matches
# the architecture spec (docs/non-ai-agent/architecture.md § Security).
DEFAULT_MAX_INPUT_BYTES = 500 * 1024 * 1024
# Per-input read timeout. Big enough for slow CDNs but short enough
# that a hung connection doesn't pin a worker forever.
DEFAULT_TIMEOUT_S = 60.0

# Some CDNs (notably Pexels' videos.pexels.com) reject the default
# ``Python-urllib/3.x`` User-Agent with HTTP 403. Present a normal
# browser UA so real stock-footage downloads (the i2v-timeout fallback
# path) succeed. Harmless for CDNs that don't gate on UA.
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def resolve_media_input(
    params: dict,
    *,
    keys: tuple[str, ...] = ("image_url", "source_url", "url"),
    label: str = "a media URL",
) -> str:
    """Return the first present, non-empty media URL among ``keys``.

    Why this exists: tools historically read a single hardcoded key with a bare
    subscript (e.g. ``params["image_url"]``). That raises ``KeyError`` — which the
    server's catch-all turns into an opaque ``HTTP 500 "internal error"`` — when a
    caller sends the URL under a different-but-equivalent key. The MCP callers are
    NOT consistent: ``create_media`` sends ``image_url``, ``run_capability`` sends
    ``source_url``, others use ``url`` / ``video_url``. A single missing-key bug
    took down yolo-detect/yolo-segment for two days because it presented as a 500.

    Accept the common aliases (order = preference) and fail with a clean, actionable
    ``ToolError(status=400)`` when none is present — never a KeyError→500. Video
    tools pass ``keys=("video_url", "source_url", "url")``.
    """
    for k in keys:
        v = params.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    raise ToolError(
        f"missing input: this capability requires {label} "
        f"(provide one of: {', '.join(keys)})",
        status=400,
    )


def url_extension(url: str) -> str:
    """Lowercase file extension (incl. the dot) from a URL path, or '' if none.

    Public alias of the internal ``_ext_from_url`` so tools can branch on input
    type (e.g. reject a video handed to an image-only capability) without
    reaching into a private helper.
    """
    return _ext_from_url(url)


# A drawtext color is an ffmpeg named color (letters) or a hex literal
# (`#rgb` / `#rrggbb`). Both forms are free of the `, = : \ '` that separate
# ffmpeg filters/options, so a validated value cannot break out of a
# `fontcolor=<color>` slot. Shared so every tool that interpolates a user color
# into a filtergraph validates it identically (H4 — the CI-tested guard behind
# the per-tool checks; the caption/lower-third sinks were F2).
_DRAWTEXT_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_DRAWTEXT_NAMED_COLOR_RE = re.compile(r"[A-Za-z]+")


# Colors documented by FFmpeg, including random.
_FFMPEG_COLOR_NAMES = frozenset("""
    aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue
    blueviolet brown burlywood cadetblue chartreuse chocolate coral cornflowerblue
    cornsilk crimson cyan darkblue darkcyan darkgoldenrod darkgray darkgreen darkkhaki
    darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
    darkslateblue darkslategray darkturquoise darkviolet deeppink deepskyblue dimgray
    dodgerblue firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite gold
    goldenrod gray green greenyellow honeydew hotpink indianred indigo ivory khaki
    lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
    lightgoldenrodyellow lightgreen lightgrey lightpink lightsalmon lightseagreen
    lightskyblue lightslategray lightsteelblue lightyellow lime limegreen linen magenta
    maroon mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen
    mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue
    mintcream mistyrose moccasin navajowhite navy oldlace olive olivedrab orange
    orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip
    peachpuff peru pink plum powderblue purple red rosybrown royalblue saddlebrown
    salmon sandybrown seagreen seashell sienna silver skyblue slateblue slategray snow
    springgreen steelblue tan teal thistle tomato turquoise violet wheat white
    whitesmoke yellow yellowgreen
    random
""".split())
_FFMPEG_HEX_COLOR_RE = re.compile(r"(?:0x|#)?[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?")
_FFMPEG_ALPHA_HEX_RE = re.compile(r"0x0*[0-9a-fA-F]{1,2}")
_FFMPEG_ALPHA_DECIMAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def validate_drawtext_color(
    color: str, *, allow_named: bool = True, ffmpeg_syntax: bool = False,
) -> str:
    """Return ``color`` if safe to interpolate into an ffmpeg drawtext
    ``fontcolor=<color>`` slot, else raise ``ToolError(status=400)``.

    Accepts a hex literal (``#rgb`` / ``#rrggbb``) always, and an ffmpeg named
    color (letters only) when ``allow_named``. Rejects anything with filter/
    option metacharacters — the F2 injection was ``color="white,movie=/opt/…"``
    where the ``,`` starts a new filter and ``movie=`` reads a local file.
    Set ffmpeg_syntax for FFmpeg's RGB/RGBA literals and optional @alpha,
    with color names checked against the documented list.
    """
    if not isinstance(color, str):
        raise ToolError("color must be a string", status=400)
    if ffmpeg_syntax:
        # FFmpeg copies up to 127 bytes after removing the hex prefix.
        color_body = color.removeprefix("#").removeprefix("0x")
        base, separator, alpha = color.partition("@")
        valid_base = _FFMPEG_HEX_COLOR_RE.fullmatch(base) or (
            allow_named and base.isascii() and base.lower() in _FFMPEG_COLOR_NAMES
        )
        if len(color_body) <= 127 and valid_base and (
            not separator or _FFMPEG_ALPHA_HEX_RE.fullmatch(alpha)
            or (_FFMPEG_ALPHA_DECIMAL_RE.fullmatch(alpha) and 0 <= float(alpha) <= 1)
        ):
            return color
        raise ToolError("color must be a valid FFmpeg color", status=400)
    if _DRAWTEXT_HEX_COLOR_RE.fullmatch(color) or (
        allow_named and _DRAWTEXT_NAMED_COLOR_RE.fullmatch(color)
    ):
        return color
    kinds = (
        "a named color or hex (#rgb / #rrggbb)"
        if allow_named
        else "hex (#rgb / #rrggbb)"
    )
    raise ToolError(f"color must be {kinds}", status=400)


def redact_url(url: str) -> str:
    """Strip the query string and fragment from ``url`` for safe echoing in
    errors/logs (H7, finding F5).

    Inputs are signed asset URLs — a GCS ``?X-Goog-Signature=…`` or a Vercel
    Blob token lives in the query, so echoing the raw URL in a ``ToolError``
    (which flows back to the caller/logs) leaks a credential. Keep
    ``scheme://host/path`` so the message still says what failed, and append
    ``?…`` when a query was present so the elision is visible.
    """
    try:
        p = urllib.parse.urlsplit(url)
        # Rebuild netloc from host[:port] only — drop any userinfo
        # (`user:pass@host`), another place a secret could hide (defense in
        # depth; signed asset URLs put the token in the query).
        host = p.hostname or ""
        if p.port:
            host = f"{host}:{p.port}"
        base = urllib.parse.urlunsplit((p.scheme, host, p.path, "", ""))
        return base + ("?…" if p.query or p.fragment else "")
    except Exception:
        return "<unparseable url>"


# Carrier-grade NAT — Python's ``ipaddress`` does NOT flag 100.64.0.0/10 as
# private, but it is internal space (and a common GKE pod CIDR), so block it
# explicitly.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _ip_is_blocked(ip: ipaddress._BaseAddress) -> bool:
    """True if an IP is in a range we must never fetch from — the cloud
    metadata server (169.254.169.254 is link-local) and every private/reserved
    range."""
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in _CGNAT_NET)
    )


def validate_url(url: str) -> None:
    """Raise ``ToolError(status=400)`` unless the HTTPS URL resolves to public addresses."""
    _validated_addresses(url)


def _validated_addresses(url: str) -> list[tuple]:
    """Resolve once and require every returned socket address to be public."""
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError as e:
        raise ToolError(f"malformed URL: {redact_url(url)}", status=400) from e
    if parsed.scheme != "https":
        raise ToolError(
            f"URL must use https://; got scheme={parsed.scheme!r}",
            status=400,
        )
    if not parsed.hostname:
        raise ToolError(f"URL missing hostname: {redact_url(url)}", status=400)
    if parsed.username is not None:
        raise ToolError("input URL must not contain user credentials", status=400)

    host = parsed.hostname
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None and _ip_is_blocked(literal):
        raise ToolError(f"input URL points at a private/reserved IP: {host}", status=400)

    try:
        infos = socket.getaddrinfo(
            host, 443 if port is None else port,
            type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            flags=socket.AI_NUMERICHOST if literal is not None else 0,
        )
    except OSError as e:
        if isinstance(e, socket.gaierror) and e.errno == socket.EAI_AGAIN:
            # "Try again" is the resolver saying the failure is temporary.
            raise TransientResolveError(f"cannot resolve host {host!r} (temporary)", status=400) from e
        raise ToolError(f"cannot resolve host {host!r}", status=400) from e
    if not infos:
        raise ToolError(f"cannot resolve host {host!r}", status=400)
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError as e:
            raise ToolError(f"cannot resolve host {host!r}", status=400) from e
        if _ip_is_blocked(ip):
            raise ToolError(f"host {host!r} resolves to a private/reserved address", status=400)
    return infos


class TransientResolveError(ToolError):
    """A DNS lookup the resolver itself called temporary (EAI_AGAIN). Still a
    ToolError for every caller that does not retry; fetch_inputs retries it."""


def _connect_to_validated_addresses(addresses: list[tuple], _target, timeout, source_address):
    last_error = OSError("no validated addresses")
    for family, socktype, proto, _, sockaddr in addresses:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            last_error = e
            if sock is not None:
                sock.close()
    raise last_error


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        def connection(host, **kwargs):
            conn = http.client.HTTPSConnection(host, **kwargs)
            # Only replace the TCP dialer. HTTPSConnection still uses the
            # request hostname for SNI and certificate verification.
            conn._create_connection = partial(_connect_to_validated_addresses, req._validated_addresses)
            return conn

        return self.do_open(connection, req, context=self._context)


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate and pin the destination for each redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        addresses = _validated_addresses(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        redirected._validated_addresses = addresses
        return redirected


def _build_safe_opener() -> urllib.request.OpenerDirector:
    # Connect directly so a proxy cannot resolve the destination independently.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _PinnedHTTPSHandler(), _ValidatingRedirectHandler(),
    )


_SAFE_OPENER = _build_safe_opener()


def require_free_space(directory: Path, min_bytes: int) -> None:
    """Raise a tool error if the filesystem has less than ``min_bytes`` free."""
    if min_bytes and shutil.disk_usage(directory).free < min_bytes:
        raise ToolError(f"insufficient disk space; need {min_bytes} bytes free", status=507)


def fetch_inputs(
    urls: Iterable[str],
    work_dir: Path,
    *,
    max_bytes: int = DEFAULT_MAX_INPUT_BYTES,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_total_bytes: int | None = None,
    min_free_bytes: int = 0,
) -> list[Path]:
    """Download every URL into ``work_dir/inputs/``. Returns local paths.

    Raises ``ToolError`` on failure. ``max_bytes`` caps each file. ``max_total_bytes``
    counts full file sizes, including cache hits. ``min_free_bytes`` sets the staging floor.

    Files are named ``input-<index>`` with **no extension** (H2): the caller's
    URL extension is attacker-controllable and is what lets a crafted ``x.m3u8``
    select ffmpeg's HLS demuxer, so it must not reach the on-disk name. Tools
    that need to branch on the declared type still read it from the URL via
    ``url_extension``; ffmpeg/ffprobe/PIL detect the real type from content.
    """
    inputs_dir = work_dir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    require_free_space(inputs_dir, min_free_bytes)
    cache = _FetchCache.from_env()
    paths: list[Path] = []
    remaining = max_total_bytes
    for i, url in enumerate(urls):
        out = inputs_dir / f"input-{i}"

        def check_size(size: int) -> None:
            if size > max_bytes:
                raise ToolError(f"input {redact_url(url)} exceeded {max_bytes} bytes", status=400)
            if remaining is not None and size > remaining:
                raise ToolError(f"input #{i} exceeds the total input limit of {max_total_bytes} bytes", status=400)

        def download(dest: Path, reserve: int = min_free_bytes) -> None:
            write_input = partial(_write_input, min_free_bytes=reserve, check_size=check_size)
            _fetch_with_retry(url, dest, i, write_input=write_input, timeout_s=timeout_s)

        if cache is None:
            download(out)
        else:
            cache.fetch(url, out, download, index=i, check_size=check_size, min_free_bytes=min_free_bytes)
        if remaining is not None:
            remaining -= out.stat().st_size
        # H2 co-requisite: refuse a crafted playlist/reference container before
        # it reaches ffmpeg. Runs on the downloaded bytes (ffprobe-guarded) —
        # on a cache hit too, so the cache never bypasses it.
        assert_safe_container(out)
        paths.append(out)
    return paths


def _fetch_with_retry(url: str, out: Path, i: int, *, write_input, timeout_s: float) -> None:
    """Download ``url`` into ``out``, retrying transient failures (see below).
    ``i`` is the input's index, used only in the error message."""
    attempt = 0
    started = time.monotonic()
    while True:
        attempt += 1
        # A retry never runs longer than the budget that is left, so the
        # per-input worst case stays near `timeout_s` + the budget instead
        # of a full `timeout_s` per attempt.
        remaining = _FETCH_RETRY_BUDGET_S - (time.monotonic() - started)
        attempt_timeout = timeout_s if attempt == 1 else max(1.0, min(timeout_s, remaining))
        try:
            _download_once(url, out, write_input=write_input, timeout_s=attempt_timeout)
            break
        except TransientResolveError as e:
            err: BaseException = e
        except ToolError:
            raise  # SSRF refusal, size cap, bad scheme: never retried
        except Exception as e:  # noqa: BLE001 - classified below
            err = e
        # A CDN that drops the connection mid-stitch used to fail the whole
        # call — measured in production (2026-09-25): a 4-scene reel lost
        # its stitch to one "Remote end closed connection without response"
        # from fal's CDN, after every scene had been rendered and billed.
        # Retry only what is TRANSIENT (dropped / reset / truncated / timed-
        # out connections, a temporary DNS failure, 429 and 5xx).
        mitigated = None
        if isinstance(err, urllib.error.HTTPError):
            mitigated = err.headers.get("x-vercel-mitigated") if err.headers is not None else None
            err.close()
        backoff = _FETCH_BACKOFF_S[attempt - 1] if attempt < _FETCH_ATTEMPTS else None
        # The budget counts from the input's first byte request, so a slow
        # download that drops after ~45s of streaming is not retried either
        # — bounded latency beats a retry for large or slow inputs.
        within_budget = (
            backoff is not None
            and time.monotonic() - started + backoff <= _FETCH_RETRY_BUDGET_S
        )
        if within_budget and (isinstance(err, TransientResolveError) or _is_transient_fetch_error(err)):
            time.sleep(backoff)
            continue
        if isinstance(err, TransientResolveError):
            raise err
        suffix = f" (after {attempt} attempts)" if attempt > 1 else ""
        # The URL is validated before building a request. Redact it here
        # so a signed query string never reaches the error message.
        # Vercel's edge answers a host that downloads too fast (~17 GETs in
        # ~15s) with 403 + `x-vercel-mitigated: challenge`, for about 10
        # minutes, for EVERY object behind it (measured 2026-09-27). A bare
        # "403: Forbidden" reads as a dead URL; say what it is.
        why = (
            f" (x-vercel-mitigated: {mitigated} — the storage CDN is rate-limiting this"
            " tool host after a burst of downloads; it clears in about 10 minutes)"
            if mitigated else ""
        )
        raise ToolError(
            f"failed to fetch input #{i} ({redact_url(url)}): {err}{suffix}{why}",
            status=400,
        ) from err


_FETCH_ATTEMPTS = 3
_FETCH_BACKOFF_S = (1.0, 3.0)
assert len(_FETCH_BACKOFF_S) >= _FETCH_ATTEMPTS - 1
# Total time one input may spend across attempts before a retry is skipped.
_FETCH_RETRY_BUDGET_S = 45.0
_TRANSIENT_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
# A cut TLS stream is the usual shape of a CDN drop over https.
_TRANSIENT_TLS = (ssl.SSLEOFError, ssl.SSLZeroReturnError)


def _is_transient_connection_error(e: BaseException) -> bool:
    if isinstance(e, ssl.SSLCertVerificationError):
        return False  # a bad certificate does not heal
    if isinstance(e, socket.gaierror):
        return e.errno == socket.EAI_AGAIN  # "try again"; NXDOMAIN is permanent
    return isinstance(e, (http.client.RemoteDisconnected, http.client.IncompleteRead,
                          ConnectionError, TimeoutError, *_TRANSIENT_TLS))


def _is_transient_fetch_error(e: BaseException) -> bool:
    """A failure worth one more try: the connection, not the request, failed."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in _TRANSIENT_HTTP_CODES
    if isinstance(e, urllib.error.URLError):
        reason = getattr(e, "reason", None)
        return isinstance(reason, BaseException) and _is_transient_connection_error(reason)
    return _is_transient_connection_error(e)


def _download_once(url: str, out: Path, *, write_input, timeout_s: float) -> None:
    """One download attempt into ``out`` (truncated first, so a retry never
    appends to a partial file)."""
    addresses = _validated_addresses(url)
    req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_USER_AGENT})
    req._validated_addresses = addresses
    with _SAFE_OPENER.open(req, timeout=timeout_s) as resp:  # noqa: S310 (addresses validated for every hop)
        size = write_input(resp, out)
        # A CDN that closes the socket mid-body makes read() return b"" instead
        # of raising, so a truncated file would reach ffmpeg as if complete.
        declared = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
        if declared is not None and declared.isdigit() and size < int(declared):
            raise http.client.IncompleteRead(b"", int(declared) - size)


def _write_input(source, out: Path, min_free_bytes: int, *, check_size=None) -> int:
    size = 0
    with out.open("wb") as fh:
        while chunk := source.read(64 * 1024):
            size += len(chunk)
            if check_size is not None:
                check_size(size)
            if min_free_bytes:
                fh.flush()
                require_free_space(out.parent, min_free_bytes + len(chunk))
            fh.write(chunk)
    return size


# ── Per-host download cache ─────────────────────────────────────────────────
#
# Vercel's edge refuses a tool host after ~17 downloads in ~15s: `HTTP Error
# 403: Forbidden` with `x-vercel-mitigated: challenge`, for about 10 minutes,
# for every object behind the Blob domain (measured 2026-09-27 — twice on
# tool-staging-1 in production, exactly 17 x 200 then 403, and once from a
# laptop against a control object; a non-browser user-agent was challenged
# too). `clean_speech` / `assemble` cut ONE uploaded take into spans — one
# ffmpeg-trim per span, then a concat — so each downloads the same source, and
# the 18th span and the stitch failed after the rest were billed.
#
# A retry cannot outlast a 10-minute block. Downloading the object once per
# host does: every tool container on a host mounts the same `/shared` volume.
# (This fixes N fetches of ONE object. A burst of 17+ DISTINCT Blob objects
# from one host still trips the challenge; that needs a different source.)
#
# - Keyed by SHA-256 of the full URL, query included: two signed URLs for one
#   object are two entries, and no URL or token reaches a filename. A signed
#   URL can therefore be served for up to the TTL after its own expiry.
# - Served for `TOOL_FETCH_CACHE_TTL_S` (600s) after download; an entry dated
#   in the future is a miss, so a planted file cannot be pinned forever.
# - One directory per uid, entries 0600. Every tool container runs as uid 1000
#   today, so they share one — `/shared` is one trust domain, not isolation.
# - Held under `TOOL_FETCH_CACHE_MAX_BYTES` (512 MiB). `/shared` is on the
#   root disk, so nothing is stored while free space is under
#   `TOOL_FETCH_CACHE_MIN_FREE_BYTES` (1 GiB).
# - Waiters wait at most `TOOL_FETCH_CACHE_LOCK_WAIT_S` (30s) for a download
#   of the same URL, then fetch it themselves.
# - A hit passes the same SSRF guard, size cap and container check as a
#   download, and ANY failure of the cache itself (disk full, permissions, a
#   stuck lock) falls back to a plain download: the cache can make a fetch
#   cheaper, never make one fail.
_FETCH_CACHE_DEFAULT_DIR = "/shared/.fetch-cache"
_FETCH_CACHE_DEFAULT_TTL_S = 600.0
_FETCH_CACHE_DEFAULT_MAX_BYTES = 512 * 1024 * 1024
_FETCH_CACHE_DEFAULT_MIN_FREE_BYTES = 1024 * 1024 * 1024
_FETCH_CACHE_DEFAULT_LOCK_WAIT_S = 30.0
_FETCH_CACHE_LOCK_POLL_S = 0.05
# A partial download older than this is a crashed writer's leftover. Far longer
# than any real download, so a sweep never deletes one still being written.
_FETCH_CACHE_PART_MAX_AGE_S = 3600.0
# Locks are striped by key prefix rather than one file per URL, so lock files
# never accumulate and are never deleted out from under a holder.
_FETCH_CACHE_LOCK_STRIPES = 256
_LOCAL_WRITE_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM}

_log = logging.getLogger(__name__)


class _FetchCache:
    def __init__(self, root: Path, *, ttl_s: float, max_bytes: int,
                 min_free_bytes: int, lock_wait_s: float):
        self.root = root
        self.dir = root / f"uid-{os.getuid()}"
        self.ttl_s = ttl_s
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.lock_wait_s = lock_wait_s

    @classmethod
    def from_env(cls) -> "_FetchCache | None":
        """The configured cache, or None when it is off.

        On by default only where the shared tool-host volume exists
        (``/shared``), so a dev machine or a test run never writes one unasked.
        ``TOOL_FETCH_CACHE_DIR=""`` (or ``off``) disables it on a host.
        """
        raw = os.environ.get("TOOL_FETCH_CACHE_DIR")
        if raw is None:
            if not os.path.isdir(os.path.dirname(_FETCH_CACHE_DEFAULT_DIR)):
                return None
            raw = _FETCH_CACHE_DEFAULT_DIR
        if raw.strip().lower() in ("", "0", "off", "false", "none"):
            return None
        env = os.environ.get
        try:
            ttl_s = float(env("TOOL_FETCH_CACHE_TTL_S", _FETCH_CACHE_DEFAULT_TTL_S))
            max_bytes = int(env("TOOL_FETCH_CACHE_MAX_BYTES", _FETCH_CACHE_DEFAULT_MAX_BYTES))
            min_free = int(env("TOOL_FETCH_CACHE_MIN_FREE_BYTES", _FETCH_CACHE_DEFAULT_MIN_FREE_BYTES))
            lock_wait_s = float(env("TOOL_FETCH_CACHE_LOCK_WAIT_S", _FETCH_CACHE_DEFAULT_LOCK_WAIT_S))
        except ValueError:
            _log.warning("fetch cache disabled: a TOOL_FETCH_CACHE_* setting is not a number")
            return None
        if ttl_s <= 0 or max_bytes <= 0:
            return None
        return cls(Path(raw), ttl_s=ttl_s, max_bytes=max_bytes,
                   min_free_bytes=max(0, min_free), lock_wait_s=max(0.0, lock_wait_s))

    def _ensure_dirs(self) -> None:
        """Create (or accept) the cache directories, refusing any that could
        redirect our writes. Raises OSError on a refusal; ``fetch`` turns that
        into a plain download.

        Checked with ``lstat`` — never following a link — because anything that
        can write ``/shared`` could otherwise point the cache at a directory it
        controls:
        - ``root`` must be a real directory, and if others can write it, it
          must be sticky (like /tmp) so nobody can rename our ``uid-N`` away;
        - ``uid-N`` and ``uid-N/locks`` must be real directories owned by this
          uid, mode 0700.

        In practice every tool container on a host runs as the same uid (1000,
        `USER livepeer` in each Dockerfile; confirmed on both hosts 2026-09-27),
        so they all share one ``uid-1000`` directory. The per-uid layout keeps a
        future root/other-uid container from colliding with it; it is NOT
        isolation between containers — `/shared` is one trust domain.
        """
        try:
            os.lstat(self.root)
        except FileNotFoundError:
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.root, 0o1777)
            except OSError:
                pass  # created concurrently by another uid; it set the mode
        st = os.lstat(self.root)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"{self.root} is not a real directory")
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            raise OSError(f"{self.root} is writable by others but not sticky")
        for d in (self.dir, self.dir / "locks"):
            try:
                os.mkdir(d, 0o700)  # does not follow a symlink at `d`
            except FileExistsError:
                pass
            st = os.lstat(d)
            if not stat.S_ISDIR(st.st_mode):
                raise OSError(f"{d} is not a real directory")
            if st.st_uid != os.getuid():
                raise OSError(f"{d} is owned by uid {st.st_uid}, not {os.getuid()}")
            if stat.S_IMODE(st.st_mode) & 0o077:
                raise OSError(f"{d} is open to other users (mode {stat.S_IMODE(st.st_mode):o})")

    def _entry_path(self, key: str) -> Path:
        return self.dir / f"{key}.bin"

    def _lock_path(self, key: str) -> Path:
        return self.dir / "locks" / f"{int(key[:4], 16) % _FETCH_CACHE_LOCK_STRIPES:03d}.lock"

    def fetch(self, url: str, out: Path, download, *, index: int, check_size,
              min_free_bytes: int) -> None:
        """Place ``url``'s bytes at ``out``: from the cache when fresh, else via
        ``download(dest)`` (which raises ToolError exactly as uncached)."""
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        entry = self._entry_path(key)
        try:
            self._ensure_dirs()
            reserve_on_cache = min_free_bytes > 0 and self.dir.stat().st_dev == out.parent.stat().st_dev
            lock = open(self._lock_path(key), "a+b")
        except OSError as e:
            _log.warning("fetch cache unavailable (%s); downloading input #%d directly", e, index)
            download(out)
            return
        with lock:
            if not self._acquire(lock):
                # Someone is still downloading a URL on this stripe. Waiting
                # longer would let one slow source stall unrelated calls.
                _log.warning("fetch cache lock busy for %.0fs; downloading input #%d directly",
                             self.lock_wait_s, index)
                download(out)
                return
            if self._serve(entry, out, url=url, check_size=check_size, min_free_bytes=min_free_bytes):
                _log.info("fetch cache hit: input #%d (%s)", index, redact_url(url))
                return
            self._sweep()
            if not self._has_room():
                _log.warning("fetch cache skipped: under %d bytes free; downloading input #%d directly",
                             self.min_free_bytes, index)
                download(out)
                return
            part = self.dir / f"{key}.{uuid.uuid4().hex}.part"
            try:
                download(part, min_free_bytes if reserve_on_cache else 0)
            except ToolError as e:
                _unlink_quietly(part)
                if not _is_local_write_error(e):
                    raise  # preserve source errors and job-volume refusals
                # The cache's own disk failed us (full, read-only, …). The
                # source may be fine — fetch it the plain way.
                _log.warning("fetch cache write failed (%s); downloading input #%d directly",
                             e.__cause__, index)
                download(out)
                return
            except BaseException:
                _unlink_quietly(part)
                raise
            try:
                os.chmod(part, 0o600)
                os.replace(part, entry)
                _place(entry, out, min_free_bytes=min_free_bytes)
            except OSError as e:
                _log.warning("fetch cache store failed (%s); using input #%d uncached", e, index)
                if part.exists():
                    try:
                        _place(part, out, min_free_bytes=min_free_bytes)
                        return
                    except OSError:
                        pass
                    finally:
                        _unlink_quietly(part)
                _unlink_quietly(out)
                download(out)
                return
            finally:
                self._sweep()
        _log.info("fetch cache miss: input #%d (%s) downloaded + stored", index, redact_url(url))

    def _acquire(self, lock) -> bool:
        deadline = time.monotonic() + self.lock_wait_s
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                # Not time.sleep: tests stub it out to make retry backoff free.
                threading.Event().wait(_FETCH_CACHE_LOCK_POLL_S)

    def _has_room(self) -> bool:
        try:
            st = os.statvfs(self.dir)
        except OSError:
            return False
        return st.f_bavail * st.f_frsize >= self.min_free_bytes

    def _serve(self, entry: Path, out: Path, *, url: str, check_size, min_free_bytes: int) -> bool:
        try:
            st = entry.stat()
        except OSError:
            return False
        age = time.time() - st.st_mtime
        if age < 0 or age > self.ttl_s:
            return False  # expired, or dated in the future (never trusted)
        # A hit skips the network, so run the guard the network path would: a
        # host that has since re-resolved privately is refused, hit or not. A
        # TEMPORARY resolve failure falls through to the download path, whose
        # retry loop is what handles those.
        try:
            validate_url(url)
        except TransientResolveError:
            return False
        check_size(st.st_size)
        try:
            _place(entry, out, min_free_bytes=min_free_bytes)
        except OSError:
            return False  # e.g. evicted between stat and link: download instead
        return True

    def _sweep(self) -> None:
        """Drop expired entries and stale partials, then the oldest entries
        until the cache fits ``max_bytes`` (in-flight partials count toward it
        but are never deleted). Best-effort; never raises."""
        try:
            now = time.time()
            live: list[tuple[float, int, Path]] = []
            parts_bytes = 0
            for p in self.dir.iterdir():
                if p.suffix not in (".bin", ".part"):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                age = now - st.st_mtime
                if p.suffix == ".part":
                    if age > _FETCH_CACHE_PART_MAX_AGE_S or age < 0:
                        _unlink_quietly(p)
                    else:
                        parts_bytes += st.st_size
                elif age > self.ttl_s or age < 0:
                    _unlink_quietly(p)
                else:
                    live.append((st.st_mtime, st.st_size, p))
            total = parts_bytes + sum(size for _, size, _ in live)
            for _, size, p in sorted(live):
                if total <= self.max_bytes:
                    break
                _unlink_quietly(p)
                total -= size
        except OSError as e:
            _log.warning("fetch cache sweep failed: %s", e)


def _is_local_write_error(e: BaseException) -> bool:
    """True when a fetch failed because OUR disk refused the write, not the
    source. Walks the cause chain the retry loop builds."""
    seen = 0
    while e is not None and seen < 5:
        if isinstance(e, OSError) and not isinstance(e, (ConnectionError, TimeoutError)) \
                and getattr(e, "errno", None) in _LOCAL_WRITE_ERRNOS \
                and not isinstance(e, urllib.error.URLError):
            return True
        e = e.__cause__
        seen += 1
    return False


def _place(entry: Path, out: Path, *, min_free_bytes: int) -> None:
    """Put a cached entry at ``out``: a hard link (same volume, no copy), else a
    copy. A failed copy leaves nothing at ``out`` — never a truncated input.
    Inputs are read-only by contract (no tool edits its input in place), which
    is what makes sharing the inode safe."""
    _unlink_quietly(out)
    try:
        os.link(entry, out)
        return
    except OSError:
        pass
    try:
        if min_free_bytes:
            with entry.open("rb") as source:
                _write_input(source, out, min_free_bytes)
        else:
            shutil.copyfile(entry, out)
    except BaseException:
        _unlink_quietly(out)
        raise


def _unlink_quietly(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass

# Protocols ffmpeg is permitted to use. Inputs are ALWAYS pre-downloaded local
# files (see ``fetch_inputs``), so no network or nested protocol is ever
# legitimately needed. Without this restriction ffmpeg uses its full default
# protocol set (file, http, https, tcp, tls, concat, subfile, …), and a crafted
# input — e.g. an HLS/ffconcat playlist named ``x.m3u8`` — can make ffmpeg follow
# an embedded ``http://169.254.169.254/…`` (metadata-server SSRF) or a remote /
# ``file:`` reference and splice the fetched bytes into the output returned to
# the caller: a credential-exfil primitive that needs no RCE. Restricting to
# file/crypto/data closes the network + nested-protocol half while still allowing
# local decode (the concat demuxer's ``file '…'`` list entries use ``file``).
# Public so every ffmpeg/ffprobe invocation across the tool tree shares one
# source of truth (tool-ffmpeg's probe/analysis passes, …).
# CONSUMERS THAT REQUIRE ``file``: the concat demuxer (``file '...'`` lists),
# ``subtitles=`` / ``-vf`` filters that read a local sidecar, and ``-loop 1 -i
# image`` all decode a local path via the ``file`` protocol. Do NOT narrow this
# set to drop ``file`` (e.g. when landing the H2 demuxer/format allow-list)
# without migrating those paths first — they would break silently.
FFMPEG_PROTOCOL_WHITELIST = "file,crypto,data"


def with_protocol_whitelist(args: list[str]) -> list[str]:
    """Insert ``-protocol_whitelist file,crypto,data`` before every ``-i``.

    For **ffmpeg** args (input given via ``-i``). ``-protocol_whitelist`` is an
    INPUT option, so it must precede each input to apply to that input's demuxer
    (and the protocols it may dereference). A caller that has already set its own
    ``-protocol_whitelist`` is respected.

    SECURITY INVARIANT: the escape hatch trusts the caller's whole arg list, so
    it self-disables if the token ``-protocol_whitelist`` appears anywhere. No
    tool may forward UNTRUSTED, caller-influenced strings as standalone arg
    elements — doing so would let an attacker pre-set a permissive whitelist and
    restore ffmpeg's full protocol set (the SSRF this guards against). Every
    current arg builder embeds user input inside a validated flag value
    (filenames, ``-vf`` filter strings), never as a bare list element; keep it
    that way.
    """
    if "-protocol_whitelist" in args:
        return list(args)
    out: list[str] = []
    for a in args:
        if a == "-i":
            out.extend(["-protocol_whitelist", FFMPEG_PROTOCOL_WHITELIST])
        out.append(a)
    return out


def ffprobe_with_protocol_whitelist(args: list[str]) -> list[str]:
    """Prepend ``-protocol_whitelist file,crypto,data`` for **ffprobe** args.

    ffprobe takes its input as a trailing positional path (not ``-i``), and the
    option applies to that input if it precedes it — so prepend it. Same intent
    as :func:`with_protocol_whitelist`: a pre-downloaded local file must not let
    ffprobe follow embedded http/metadata/remote references.
    """
    if "-protocol_whitelist" in args:
        return list(args)
    return ["-protocol_whitelist", FFMPEG_PROTOCOL_WHITELIST, *args]


# Container/demuxer types that dereference OTHER files or URLs (playlists,
# manifests, multi-file image sequences). H1 (-protocol_whitelist) makes ffmpeg
# refuse to FOLLOW a metadata/remote URL; this set is its co-requisite — it
# refuses the reference demuxer itself, closing the local `file:` read half a
# crafted `x.m3u8`/`x.ffconcat` (segment = `file:///opt/tool-app/.env`) would use.
# No legitimate creative input to any tool cap is a playlist/manifest, and a
# single still image demuxes as `png_pipe`/`jpeg_pipe` (NOT `image2`), so real
# inputs are unaffected (verified across mp4/webm/mov/png/jpeg/mp3/wav/gif/srt).
#
# RESIDUAL this does NOT cover: a `mov`/`mp4` with an external-data-reference
# (`dref`/`url ` box) pointing at a local path probes as `mov,mp4,…` — a valid
# format-name — so a format-name denylist cannot catch it. That local-file-read
# is closed instead by ffmpeg's `enable_drefs=0` DEFAULT (we never pass
# `-enable_drefs`; asserted by test_no_dref_enable_in_ffmpeg_args). Don't ever
# enable drefs on a fetched input.
UNSAFE_CONTAINER_FORMATS = frozenset({
    "hls", "applehttp", "concat", "ffconcat",
    "image2", "image2pipe", "mpjpeg",
    "sdp", "rtp", "rtsp", "dash", "webm_dash_manifest",
})


def _probe_format_name(path: Path) -> str:
    """ffprobe's comma-joined ``format_name`` for a local file, or ``""`` if it
    cannot be identified. Runs under ``-protocol_whitelist file`` so re-parsing
    the (attacker-controlled) bytes cannot itself follow references (H1).

    Any probe failure (non-zero exit, timeout, ffprobe missing/unexecutable)
    returns ``""`` — which ``assert_safe_container`` treats as unidentifiable and
    rejects with a clean 400. Fails closed, never escapes as a raw 500.
    """
    try:
        proc = subprocess.run(
            ["ffprobe", *ffprobe_with_protocol_whitelist(
                ["-v", "error", "-show_entries", "format=format_name",
                 "-of", "default=nw=1:nk=1", str(path)])],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return (proc.stdout or "").strip()


def assert_safe_container(path: Path) -> None:
    """Reject a fetched input whose real container is a reference/playlist
    demuxer, or that cannot be identified as a supported media container.

    Co-requisite to ``run_ffmpeg``'s protocol whitelist (H2): a neutral on-disk
    filename already stops the attacker picking a demuxer by extension, and this
    stops one being picked by content — together they close the crafted-playlist
    local-file-read / SSRF primitive that H1 alone leaves open.

    No-op when ``ffprobe`` is absent (a non-ffmpeg tool such as yolo, whose
    PIL/OpenCV readers don't dereference embedded file/URL references), so the
    check runs exactly where ffmpeg would later parse the bytes.
    """
    if shutil.which("ffprobe") is None:
        return
    fmt = _probe_format_name(path)
    tokens = {t.strip() for t in fmt.split(",") if t.strip()}
    if not tokens:
        raise ToolError(
            "input could not be identified as a supported media container",
            status=400,
        )
    bad = sorted(tokens & UNSAFE_CONTAINER_FORMATS)
    if bad:
        raise ToolError(
            f"input container type not allowed: {bad[0]}",
            status=400,
        )


def run_ffmpeg(
    args: list[str], *, timeout_s: float = 300.0, max_file_bytes: int | None = None,
) -> str:
    """Return FFmpeg stderr on success. Raise ``ToolError`` on non-zero exit.

    The first elements of ``args`` are typically input flags (``-i path``);
    the SDK doesn't parse them. ffmpeg binary is resolved from PATH —
    the tool container is responsible for installing it.

    Every input is constrained to ``file,crypto,data`` protocols
    (``with_protocol_whitelist``) — inputs are local files, so this is
    transparent to legitimate use and blocks the network/SSRF + nested-protocol
    dereference (e.g. an embedded ``http://169.254.169.254`` in a crafted
    playlist). It does NOT block local-file-read via ``file:`` — that needs the
    separate demuxer/format allow-list (H2).

    max_file_bytes sets a per-file write limit in the FFmpeg process.
    """
    cmd = ["ffmpeg"] + with_protocol_whitelist(args)
    if max_file_bytes is not None:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise ToolError("ffmpeg not installed in container", status=500)
        # Set the limit in a fresh interpreter before replacing it with FFmpeg.
        cmd = [sys.executable, "-c", """
import os
import resource
import sys

limit = int(sys.argv[1])
soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
if soft != resource.RLIM_INFINITY:
    limit = min(limit, soft)
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
os.execv(sys.argv[2], sys.argv[2:])
""", str(max_file_bytes), ffmpeg, *cmd[1:]]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            text=True,
        )
    except subprocess.TimeoutExpired as e:
        raise ToolError(f"ffmpeg timed out after {timeout_s}s", status=502) from e
    except FileNotFoundError as e:
        raise ToolError("ffmpeg not installed in container", status=500) from e
    if proc.returncode != 0:
        # Trim stderr — ffmpeg can be very chatty.
        tail = proc.stderr.strip().splitlines()[-12:] if proc.stderr else []
        msg = "\n".join(tail) or "(no stderr)"
        raise ToolError(
            f"ffmpeg exited {proc.returncode}: {msg}",
            status=502,
        )
    return proc.stderr


def flat_concat_args(inputs: list[Path], transition: str) -> list[str]:
    """Build the ``-i ... -filter_complex ...`` args for ffmpeg-concat.

    Supports three transitions: ``cut`` (no transition), ``crossfade-300``
    (300ms xfade), ``fade-black`` (300ms fade through black). Other
    values raise ``ToolError``.
    """
    if transition not in ("cut", "crossfade-300", "fade-black"):
        raise ToolError(
            f"unknown transition {transition!r}; must be one of "
            f"['cut', 'crossfade-300', 'fade-black']",
            status=400,
        )
    args: list[str] = []
    for p in inputs:
        args.extend(["-i", str(p)])
    if transition == "cut":
        # Use the concat demuxer for cuts — fastest, copy-mode-eligible.
        # We've already loaded the inputs as -i above; here we override
        # to a filter_complex chain so all inputs share encoder settings.
        n = len(inputs)
        chain = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(n))
        args.extend([
            "-filter_complex",
            f"{chain}concat=n={n}:v=1:a=1[v][a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
        ])
    elif transition == "crossfade-300":
        # xfade between every adjacent pair; 0.3s overlap.
        # For >2 clips this requires chained xfades; keep simple for 2.
        if len(inputs) != 2:
            raise ToolError(
                "crossfade-300 currently supports exactly 2 clips; "
                "use cut or fade-black for longer sequences",
                status=400,
            )
        args.extend([
            "-filter_complex",
            "[0:v][1:v]xfade=transition=fade:duration=0.3:offset=4.7[v];"
            "[0:a][1:a]acrossfade=d=0.3[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
        ])
    elif transition == "fade-black":
        # Fade out → black → fade in. Same length constraint as crossfade.
        if len(inputs) != 2:
            raise ToolError(
                "fade-black currently supports exactly 2 clips",
                status=400,
            )
        args.extend([
            "-filter_complex",
            "[0:v][1:v]xfade=transition=fadeblack:duration=0.3:offset=4.7[v];"
            "[0:a][1:a]acrossfade=d=0.3[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
        ])
    return args


def _ext_from_url(url: str) -> str:
    """Extract a file extension from the URL path. Returns "" if absent."""
    try:
        path = urllib.parse.urlparse(url).path
    except Exception:
        return ""
    if not path or "." not in os.path.basename(path):
        return ""
    return os.path.splitext(path)[1].lower()
