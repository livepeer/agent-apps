"""Unit tests for the runtime helpers (sdk module)."""

from __future__ import annotations

import errno
import io
import socket
import ssl
from types import SimpleNamespace

import pytest

from livepeer_tool_sdk import sdk
from livepeer_tool_sdk.errors import ToolError


@pytest.fixture(autouse=True)
def _no_fetch_cache(monkeypatch):
    """The per-host fetch cache is on wherever ``/shared`` exists. Keep every
    test hermetic: off unless a test turns it on (see TestFetchCache)."""
    monkeypatch.setenv("TOOL_FETCH_CACHE_DIR", "")


class TestResolveMediaInput:
    """resolve_media_input turns the KeyError→500 media-key mismatch into a
    tolerant lookup + clean 400. This is the systematic tool-side fix for the
    yolo-detect/segment outage (mirrors the client-side alias in the MCP)."""

    def test_prefers_first_key_in_order(self):
        params = {"image_url": "https://x/a.jpg", "source_url": "https://x/b.jpg"}
        assert sdk.resolve_media_input(params) == "https://x/a.jpg"

    def test_falls_back_to_source_url(self):
        assert (
            sdk.resolve_media_input({"source_url": "https://x/b.jpg"})
            == "https://x/b.jpg"
        )

    def test_falls_back_to_url(self):
        assert sdk.resolve_media_input({"url": "https://x/c.jpg"}) == "https://x/c.jpg"

    def test_strips_whitespace(self):
        assert sdk.resolve_media_input({"image_url": "  https://x/a.jpg  "}) == "https://x/a.jpg"

    def test_missing_raises_clean_400(self):
        with pytest.raises(ToolError) as exc:
            sdk.resolve_media_input({}, label="an image URL")
        assert exc.value.status == 400
        assert "missing input" in exc.value.message.lower()
        assert "an image URL" in exc.value.message

    def test_empty_string_is_treated_as_missing(self):
        with pytest.raises(ToolError):
            sdk.resolve_media_input({"image_url": "   "})

    def test_custom_keys_for_video_tools(self):
        assert (
            sdk.resolve_media_input(
                {"video_url": "https://x/v.mp4"},
                keys=("video_url", "source_url", "url"),
            )
            == "https://x/v.mp4"
        )


class TestURLExtension:
    def test_basic(self):
        assert sdk.url_extension("https://x/clip.MP4") == ".mp4"

    def test_ignores_query_string(self):
        assert sdk.url_extension("https://x/a.jpg?sig=abc&t=1") == ".jpg"

    def test_no_extension(self):
        assert sdk.url_extension("https://x/noext") == ""


class TestValidateURL:
    def test_https_public_literal_passes(self):
        sdk.validate_url("https://93.184.216.34/file.mp4")

    def test_url_credentials_rejected_before_resolution(self, monkeypatch):
        def unexpected_resolution(*args, **kwargs):
            pytest.fail("credential-bearing URLs must be rejected before resolution")

        monkeypatch.setattr(socket, "getaddrinfo", unexpected_resolution)
        with pytest.raises(ToolError, match="must not contain user credentials") as exc:
            sdk.validate_url("https://user:secret@example.com:8443/file.mp4")
        assert "secret" not in str(exc.value)

    def test_http_rejected(self):
        with pytest.raises(ToolError, match="https"):
            sdk.validate_url("http://example.com/file.mp4")

    def test_loopback_rejected(self):
        with pytest.raises(ToolError, match="private"):
            sdk.validate_url("https://127.0.0.1/file.mp4")

    def test_link_local_metadata_rejected(self):
        # GCP / AWS metadata server.
        with pytest.raises(ToolError, match="private"):
            sdk.validate_url("https://169.254.169.254/computeMetadata/v1/")

    def test_private_192_rejected(self):
        with pytest.raises(ToolError, match="private"):
            sdk.validate_url("https://192.168.1.50/x")

    def test_private_10_rejected(self):
        with pytest.raises(ToolError, match="private"):
            sdk.validate_url("https://10.0.0.1/x")

    def test_malformed_rejected(self):
        with pytest.raises(ToolError):
            sdk.validate_url("not a url at all")

    def test_no_scheme_rejected(self):
        with pytest.raises(ToolError, match="https"):
            sdk.validate_url("example.com/file.mp4")


class TestFlatConcatArgs:
    def test_unknown_transition_rejected(self):
        with pytest.raises(ToolError, match="unknown transition"):
            sdk.flat_concat_args([], "spin")

    def test_cut_two_clips(self, tmp_path):
        a = tmp_path / "a.mp4"
        b = tmp_path / "b.mp4"
        a.write_bytes(b"")
        b.write_bytes(b"")
        args = sdk.flat_concat_args([a, b], "cut")
        assert "-i" in args
        assert str(a) in args
        assert str(b) in args
        # Cut path uses the concat filter.
        assert any("concat=n=2" in s for s in args)

    def test_crossfade_300_three_clips_rejected(self, tmp_path):
        clips = [tmp_path / f"c{i}.mp4" for i in range(3)]
        for c in clips:
            c.write_bytes(b"")
        with pytest.raises(ToolError, match="exactly 2 clips"):
            sdk.flat_concat_args(clips, "crossfade-300")

    def test_crossfade_300_two_clips_uses_xfade_filter(self, tmp_path):
        clips = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
        for c in clips:
            c.write_bytes(b"")
        args = sdk.flat_concat_args(clips, "crossfade-300")
        joined = " ".join(args)
        assert "xfade=transition=fade" in joined
        assert "acrossfade" in joined

    def test_fade_black_uses_fadeblack(self, tmp_path):
        clips = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
        for c in clips:
            c.write_bytes(b"")
        args = sdk.flat_concat_args(clips, "fade-black")
        assert any("fadeblack" in s for s in args)


class TestExtFromURL:
    def test_extracts_extension(self):
        # _ext_from_url is module-private but worth pinning.
        assert sdk._ext_from_url("https://x.com/foo.mp4") == ".mp4"
        assert sdk._ext_from_url("https://x.com/foo.MP4?q=1") == ".mp4"
        assert sdk._ext_from_url("https://x.com/foo") == ""
        assert sdk._ext_from_url("https://x.com/") == ""


class _FakeResp:
    """Minimal context-manager stand-in for urlopen's return value."""

    def __init__(self, payload: bytes):
        self._chunks = [payload]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _n=-1):
        return self._chunks.pop(0) if self._chunks else b""


def _patch_fetch(monkeypatch, payload=b"data"):
    """Stub public DNS and the response for tests that don't need the transport."""
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr(sdk._SAFE_OPENER, "open", lambda req, timeout=None: _FakeResp(payload))


class TestFetchInputs:
    def test_fetched_file_has_no_extension(self, tmp_path, monkeypatch):
        """H2/F3: the on-disk name must NOT carry the caller's URL extension."""
        _patch_fetch(monkeypatch)
        monkeypatch.setattr(sdk, "assert_safe_container", lambda p: None)
        paths = sdk.fetch_inputs(["https://cdn.example.com/evil.m3u8"], tmp_path)
        assert len(paths) == 1
        assert paths[0].name == "input-0" and paths[0].suffix == ""

    def test_fetch_rejects_unsafe_container(self, tmp_path, monkeypatch):
        """H2: a fetched input that probes as a reference demuxer is rejected."""
        _patch_fetch(monkeypatch, payload=b"#EXTM3U")
        monkeypatch.setattr(sdk.shutil, "which", lambda _n: "/usr/bin/ffprobe")
        monkeypatch.setattr(sdk, "_probe_format_name", lambda p: "hls")
        with pytest.raises(ToolError, match="container type not allowed"):
            sdk.fetch_inputs(["https://cdn.example.com/clip.m3u8"], tmp_path)


class TestSSRFResolveGuard:
    """H8/F7: validate_url resolves DNS hosts and refuses any that map to a
    private/metadata address; redirects are re-validated."""

    def _dns(self, monkeypatch, addr):
        import socket as _s
        monkeypatch.setattr(
            sdk.socket, "getaddrinfo",
            lambda *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", (addr, 443))],
        )

    def test_public_dns_passes(self, monkeypatch):
        self._dns(monkeypatch, "93.184.216.34")
        sdk.validate_url("https://cdn.example.com/a.mp4")  # no raise

    def test_dns_to_metadata_rejected(self, monkeypatch):
        self._dns(monkeypatch, "169.254.169.254")
        with pytest.raises(ToolError, match="private/reserved"):
            sdk.validate_url("https://evil.example.com/a.mp4")

    def test_dns_to_private_rejected(self, monkeypatch):
        self._dns(monkeypatch, "10.0.0.5")
        with pytest.raises(ToolError, match="private/reserved"):
            sdk.validate_url("https://internal.example.com/a.mp4")

    def test_literal_metadata_ip_rejected(self):
        with pytest.raises(ToolError, match="private/reserved"):
            sdk.validate_url("https://169.254.169.254/latest/meta-data/")

    def test_unresolvable_host_rejected(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("Name or service not known")
        monkeypatch.setattr(sdk.socket, "getaddrinfo", boom)
        with pytest.raises(ToolError, match="cannot resolve host"):
            sdk.validate_url("https://nope.invalid/a.mp4")

    def test_redirect_handler_revalidates(self, monkeypatch):
        # a redirect to the metadata server must be refused by the handler
        self._dns(monkeypatch, "169.254.169.254")
        h = sdk._ValidatingRedirectHandler()
        with pytest.raises(ToolError, match="private/reserved"):
            h.redirect_request(None, None, 302, "Found", {}, "https://evil.example.com/x")


def test_fetch_pins_each_https_hop(tmp_path, monkeypatch):
    ipv6 = ("2606:4700::6810:1", 443, 0, 0)
    origin = ("93.184.216.34", 443)
    cdn = ("1.1.1.1", 8443)
    resolutions = []
    connections = []
    requests = []
    tls = []
    closed = []
    responses = iter([
        b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\n"
        b"Location: https://cdn.example.com:8443/media.mp4?version=1\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nmedia",
    ])

    def resolve(host, port, **kwargs):
        resolutions.append((host, port))
        return {
            ("origin.example.com", 443): [
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ipv6),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", origin),
            ],
            ("cdn.example.com", 8443): [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", cdn),
            ],
        }[host, port]

    class FakeSocket:
        def __init__(self, family, socktype, proto):
            self.family = family

        def settimeout(self, timeout):
            assert timeout == sdk.DEFAULT_TIMEOUT_S

        def connect(self, address):
            self.address = address
            connections.append((self.family, address))
            if address == ipv6:
                raise ConnectionRefusedError

        def setsockopt(self, *args):
            pass

        def sendall(self, data):
            requests.append(data)

        def makefile(self, mode):
            return io.BytesIO(next(responses))

        def close(self):
            closed.append(self.address)

    def wrap(context, sock, *, server_hostname):
        tls.append((server_hostname, context.check_hostname, context.verify_mode))
        return sock

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", FakeSocket)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    monkeypatch.setattr(sdk, "assert_safe_container", lambda p: None)
    monkeypatch.setattr(sdk.urllib.request, "getproxies", lambda: {"https": "http://proxy.example.com:3128"})
    monkeypatch.setattr(sdk.urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(sdk, "_SAFE_OPENER", sdk._build_safe_opener())

    [path] = sdk.fetch_inputs(["https://origin.example.com/input.mp4"], tmp_path)

    assert path.read_bytes() == b"media"
    assert resolutions == [("origin.example.com", 443), ("cdn.example.com", 8443)]
    assert connections == [(socket.AF_INET6, ipv6), (socket.AF_INET, origin), (socket.AF_INET, cdn)]
    assert ipv6 in closed
    assert tls == [(host, True, ssl.CERT_REQUIRED) for host in ("origin.example.com", "cdn.example.com")]
    assert b"\r\nHost: origin.example.com\r\n" in requests[0]
    assert b"\r\nHost: cdn.example.com:8443\r\n" in requests[1]
    assert requests[1].startswith(b"GET /media.mp4?version=1 HTTP/1.1\r\n")
    assert all(b"\r\nUser-Agent: Mozilla/" in request for request in requests)


class TestSafeContainer:
    """assert_safe_container refuses playlist/reference demuxers (H2 co-requisite
    to H1) while passing every real media container."""

    def _patch(self, monkeypatch, *, ffprobe=True, fmt=""):
        monkeypatch.setattr(sdk.shutil, "which", lambda _n: "/usr/bin/ffprobe" if ffprobe else None)
        monkeypatch.setattr(sdk, "_probe_format_name", lambda p: fmt)

    def test_rejects_hls(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, fmt="hls")
        with pytest.raises(ToolError, match="not allowed: hls"):
            sdk.assert_safe_container(tmp_path / "x")

    def test_rejects_concat_and_ffconcat(self, monkeypatch, tmp_path):
        for f in ("concat", "ffconcat", "image2", "image2pipe"):
            self._patch(monkeypatch, fmt=f)
            with pytest.raises(ToolError, match="not allowed"):
                sdk.assert_safe_container(tmp_path / "x")

    def test_rejects_unidentifiable(self, monkeypatch, tmp_path):
        # empty format_name = ffprobe couldn't parse it → refuse.
        self._patch(monkeypatch, fmt="")
        with pytest.raises(ToolError, match="could not be identified"):
            sdk.assert_safe_container(tmp_path / "x")

    def test_passes_real_media(self, monkeypatch, tmp_path):
        # the real format_name values measured across the input matrix
        for fmt in (
            "mov,mp4,m4a,3gp,3g2,mj2",  # mp4/mov
            "matroska,webm",             # webm
            "png_pipe",                   # single png (NOT image2)
            "jpeg_pipe",                  # single jpeg
            "mp3", "wav", "gif", "srt",
        ):
            self._patch(monkeypatch, fmt=fmt)
            sdk.assert_safe_container(tmp_path / "x")  # must not raise

    def test_noop_without_ffprobe(self, monkeypatch, tmp_path):
        # a non-ffmpeg tool (yolo) has no ffprobe; the check skips rather than
        # rejecting every input.
        self._patch(monkeypatch, ffprobe=False, fmt="hls")
        sdk.assert_safe_container(tmp_path / "x")  # must not raise

    def test_denylist_has_core_reference_demuxers(self):
        assert {"hls", "concat", "ffconcat", "image2", "image2pipe"} <= sdk.UNSAFE_CONTAINER_FORMATS


class TestProtocolWhitelist:
    """run_ffmpeg constrains every input to file/crypto/data protocols so a
    crafted media file cannot make ffmpeg follow embedded http/metadata or
    remote/file references and exfil the bytes into the output (no-RCE SSRF/
    file-read). ``-protocol_whitelist`` is a per-input option → must precede
    each ``-i``."""

    WL = ["-protocol_whitelist", "file,crypto,data"]

    def test_inserts_before_single_input(self):
        assert sdk.with_protocol_whitelist(["-i", "in.mp4", "out.mp4"]) == [
            *self.WL,
            "-i",
            "in.mp4",
            "out.mp4",
        ]

    def test_inserts_before_every_input(self):
        out = sdk.with_protocol_whitelist(
            ["-i", "a.mp4", "-i", "b.mp4", "-filter_complex", "concat", "out.mp4"]
        )
        # one whitelist per -i, each immediately preceding its input
        assert out == [
            *self.WL, "-i", "a.mp4",
            *self.WL, "-i", "b.mp4",
            "-filter_complex", "concat", "out.mp4",
        ]

    def test_preserves_preceding_input_options(self):
        # -f/-ss/-safe stay with their input; the whitelist lands right before -i
        out = sdk.with_protocol_whitelist(["-f", "concat", "-safe", "0", "-i", "list.txt", "out.mp4"])
        assert out == ["-f", "concat", "-safe", "0", *self.WL, "-i", "list.txt", "out.mp4"]

    def test_respects_explicit_caller_whitelist(self):
        # a caller that set its own -protocol_whitelist is not overridden
        args = ["-protocol_whitelist", "file", "-i", "in.mp4", "out.mp4"]
        assert sdk.with_protocol_whitelist(args) == args

    def test_no_input_is_unchanged(self):
        assert sdk.with_protocol_whitelist(["-version"]) == ["-version"]

    def test_ffprobe_prepends_whitelist(self):
        # ffprobe takes a positional input path (not -i) → prepend the option
        out = sdk.ffprobe_with_protocol_whitelist(
            ["-v", "error", "-print_format", "json", "in.mp4"]
        )
        assert out == [*self.WL, "-v", "error", "-print_format", "json", "in.mp4"]

    def test_ffprobe_respects_explicit_whitelist(self):
        args = ["-protocol_whitelist", "https,tls,tcp", "https://x/y.mp4"]
        assert sdk.ffprobe_with_protocol_whitelist(args) == args

    def test_run_ffmpeg_applies_it(self, monkeypatch):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd

            class R:
                returncode = 0
                stderr = ""

            return R()

        monkeypatch.setattr(sdk.subprocess, "run", fake_run)
        sdk.run_ffmpeg(["-i", "in.mp4", "out.mp4"])
        assert captured["cmd"] == ["ffmpeg", *self.WL, "-i", "in.mp4", "out.mp4"]


class TestRedactURL:
    """H7/F5: signed-asset URLs carry an auth token in the query string, so a
    ToolError must not echo the raw URL."""

    def test_strips_query_keeps_base(self):
        assert sdk.redact_url("https://x/a/b.mp4?X-Goog-Signature=SECRET&t=1") == "https://x/a/b.mp4?…"

    def test_strips_fragment(self):
        assert sdk.redact_url("https://x/a/b.png?token=abc#frag") == "https://x/a/b.png?…"

    def test_no_query_unchanged(self):
        assert sdk.redact_url("https://x/a/b.mp4") == "https://x/a/b.mp4"

    def test_never_contains_the_token(self):
        red = sdk.redact_url("https://blob/uploads/f.png?token=supersecret123")
        assert "supersecret123" not in red and "token" not in red


class TestDrawtextColor:
    """validate_drawtext_color (H3/H4, F2): the shared guard for any user color
    interpolated into an ffmpeg drawtext `fontcolor=` slot. CI-tested here so a
    future tool that builds a filtergraph validates colors identically."""

    def test_named_and_hex_pass(self):
        for c in ("white", "red", "Black", "lightgoldenrodyellow", "#fff", "#ffffff", "#d4a574"):
            assert sdk.validate_drawtext_color(c) == c

    def test_injection_rejected(self):
        for c in ("white,movie=/opt/tool-app/.env", "a=b", "white@0.5", "#:x=1", "#,hflip", "#a,b=cd"):
            with pytest.raises(ToolError, match="color must be"):
                sdk.validate_drawtext_color(c)

    def test_trailing_newline_rejected(self):
        # fullmatch, not match+$: a trailing newline must not slip through.
        for c in ("white\n", "#ffffff\n"):
            with pytest.raises(ToolError):
                sdk.validate_drawtext_color(c)

    def test_hex_only_mode_rejects_named(self):
        # lower-third brand_color: a specific hue, no named colors.
        assert sdk.validate_drawtext_color("#d4a574", allow_named=False) == "#d4a574"
        with pytest.raises(ToolError, match="hex"):
            sdk.validate_drawtext_color("white", allow_named=False)

    def test_bad_hex_charset_rejected(self):
        for c in ("#fffffg", "#gg", "#12"):
            with pytest.raises(ToolError):
                sdk.validate_drawtext_color(c, allow_named=False)


class TestFetchInputsTransientRetry:
    """A CDN that drops the connection used to fail the whole tool call. Measured
    in production 2026-09-25: a 4-scene reel lost its stitch to one "Remote end
    closed connection without response" from fal's CDN after every scene had
    been rendered and billed. Transient failures retry; request failures don't."""

    def _setup(self, monkeypatch, outcomes):
        import socket as _s
        monkeypatch.setattr(
            sdk.socket, "getaddrinfo",
            lambda *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        monkeypatch.setattr(sdk, "assert_safe_container", lambda p: None)
        sleeps: list = []
        monkeypatch.setattr(sdk.time, "sleep", lambda s: sleeps.append(s))
        calls = {"n": 0}

        def fake_open(req, timeout=None):
            calls["n"] += 1
            o = outcomes.pop(0)
            if isinstance(o, BaseException):
                raise o
            return _FakeResp(o)

        monkeypatch.setattr(sdk._SAFE_OPENER, "open", fake_open)
        return calls, sleeps

    def test_a_dropped_connection_is_retried_and_the_input_is_complete(self, tmp_path, monkeypatch):
        import http.client
        calls, sleeps = self._setup(monkeypatch, [http.client.RemoteDisconnected("Remote end closed connection without response"), b"good"])
        paths = sdk.fetch_inputs(["https://fal.test/files/x.mp4"], tmp_path)
        assert calls["n"] == 2 and sleeps == [1.0]
        assert paths[0].read_bytes() == b"good"  # truncated, never appended

    def test_a_5xx_is_retried(self, tmp_path, monkeypatch):
        import urllib.error
        calls, _ = self._setup(monkeypatch, [urllib.error.HTTPError("u", 503, "busy", {}, None), b"ok"])
        sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert calls["n"] == 2

    def test_a_4xx_is_not_retried(self, tmp_path, monkeypatch):
        import urllib.error
        calls, sleeps = self._setup(monkeypatch, [urllib.error.HTTPError("u", 404, "missing", {}, None), b"never"])
        with pytest.raises(ToolError) as exc:
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert calls["n"] == 1 and sleeps == []
        assert "attempts" not in exc.value.message

    def test_gives_up_after_three_attempts_and_says_so(self, tmp_path, monkeypatch):
        calls, sleeps = self._setup(monkeypatch, [ConnectionResetError("reset")] * 3)
        with pytest.raises(ToolError) as exc:
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4?sig=SECRET"], tmp_path)
        assert calls["n"] == 3 and sleeps == [1.0, 3.0]
        assert "after 3 attempts" in exc.value.message and "SECRET" not in exc.value.message
        assert "sig=" not in exc.value.message

    def test_the_size_cap_is_not_retried(self, tmp_path, monkeypatch):
        calls, _ = self._setup(monkeypatch, [b"x" * 50, b"x" * 50])
        with pytest.raises(ToolError, match="exceeded"):
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path, max_bytes=10)
        assert calls["n"] == 1


class _ShortResp(_FakeResp):
    """A response that declares more bytes than it delivers — a CDN closing
    the socket mid-body, where read() returns b"" instead of raising."""

    def __init__(self, payload: bytes, declared: int):
        super().__init__(payload)
        self.headers = {"Content-Length": str(declared)}


class TestFetchInputsTransientClassification(TestFetchInputsTransientRetry):
    def test_a_truncated_body_is_retried_not_passed_to_ffmpeg(self, tmp_path, monkeypatch):
        calls, _ = self._setup(monkeypatch, [])
        outcomes = [_ShortResp(b"x" * 100, 1_000_000), _ShortResp(b"complete", 8)]
        monkeypatch.setattr(sdk._SAFE_OPENER, "open", lambda req, timeout=None: outcomes.pop(0))
        paths = sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert paths[0].read_bytes() == b"complete"

    def test_a_truncated_body_that_never_completes_fails(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, [])
        monkeypatch.setattr(sdk._SAFE_OPENER, "open", lambda req, timeout=None: _ShortResp(b"x" * 10, 999))
        with pytest.raises(ToolError, match="after 3 attempts"):
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)

    @pytest.mark.parametrize("reason_factory,transient", [
        (lambda: __import__("ssl").SSLCertVerificationError("certificate verify failed"), False),
        (lambda: __import__("socket").gaierror(__import__("socket").EAI_NONAME, "Name or service not known"), False),
        (lambda: __import__("socket").gaierror(__import__("socket").EAI_AGAIN, "Temporary failure"), True),
        (lambda: __import__("ssl").SSLError("wrong version number"), False),
        (lambda: ConnectionRefusedError("refused"), True),
    ])
    def test_url_error_reasons_are_classified(self, reason_factory, transient):
        import urllib.error
        assert sdk._is_transient_fetch_error(urllib.error.URLError(reason_factory())) is transient

    def test_a_cut_tls_stream_is_transient(self):
        import ssl
        assert sdk._is_transient_fetch_error(ssl.SSLEOFError("EOF occurred in violation of protocol"))

    def test_a_429_is_retried(self, tmp_path, monkeypatch):
        import urllib.error
        calls, _ = self._setup(monkeypatch, [urllib.error.HTTPError("u", 429, "slow down", {}, None), b"ok"])
        sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert calls["n"] == 2

    def test_a_timeout_that_used_the_budget_is_not_retried(self, tmp_path, monkeypatch):
        calls, sleeps = self._setup(monkeypatch, [TimeoutError("timed out"), b"never"])
        clock = iter([0.0, 0.0])  # start, attempt 1 begins; then 60s have passed
        monkeypatch.setattr(sdk.time, "monotonic", lambda: next(clock, 60.0))
        with pytest.raises(ToolError, match="timed out"):
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert calls["n"] == 1 and sleeps == []

    def test_a_redirect_to_a_private_host_is_not_retried(self, tmp_path, monkeypatch):
        calls, _ = self._setup(monkeypatch, [ToolError("redirect to a private address", status=400), b"never"])
        with pytest.raises(ToolError, match="private"):
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert calls["n"] == 1

    def test_every_attempt_is_ssrf_validated(self, tmp_path, monkeypatch):
        import http.client
        self._setup(monkeypatch, [http.client.RemoteDisconnected("x"), b"ok"])
        seen = []
        real = sdk.socket.getaddrinfo

        def resolve(host, port, **kwargs):
            seen.append((host, port))
            return real(host, port, **kwargs)

        monkeypatch.setattr(sdk.socket, "getaddrinfo", resolve)
        sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert seen == [("cdn.example.com", 443)] * 2


class TestFetchInputsRetryBudgetAndDns(TestFetchInputsTransientRetry):
    def test_a_retry_never_runs_past_the_remaining_budget(self, tmp_path, monkeypatch):
        import urllib.error
        self._setup(monkeypatch, [])
        timeouts = []
        outcomes = [urllib.error.HTTPError("u", 503, "busy", {}, None), b"ok"]

        def fake_open(req, timeout=None):
            timeouts.append(timeout)
            o = outcomes.pop(0)
            if isinstance(o, BaseException):
                raise o
            return _FakeResp(o)

        monkeypatch.setattr(sdk._SAFE_OPENER, "open", fake_open)
        clock = iter([0.0, 40.0, 40.0, 40.0])  # the 503 arrived after 40s
        monkeypatch.setattr(sdk.time, "monotonic", lambda: next(clock, 41.0))
        sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert timeouts[0] == sdk.DEFAULT_TIMEOUT_S
        assert timeouts[1] <= sdk._FETCH_RETRY_BUDGET_S - 40.0  # never a fresh 60s

    def test_a_temporary_dns_failure_is_retried(self, tmp_path, monkeypatch):
        import socket as _s
        self._setup(monkeypatch, [b"ok"])
        answers = [_s.gaierror(_s.EAI_AGAIN, "Temporary failure in name resolution"),
                   [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]]

        def resolve(*a, **k):
            o = answers.pop(0)
            if isinstance(o, BaseException):
                raise o
            return o

        monkeypatch.setattr(sdk.socket, "getaddrinfo", resolve)
        paths = sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert paths[0].read_bytes() == b"ok"

    def test_an_unknown_host_is_not_retried(self, tmp_path, monkeypatch):
        import socket as _s
        calls, sleeps = self._setup(monkeypatch, [b"never"])

        def nxdomain(*a, **k):
            raise _s.gaierror(_s.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(sdk.socket, "getaddrinfo", nxdomain)
        with pytest.raises(ToolError, match="cannot resolve host"):
            sdk.fetch_inputs(["https://nope.example.com/a.mp4"], tmp_path)
        assert sleeps == [] and calls["n"] == 0


class TestFetchCache:
    """Vercel Blob refuses a tool host after ~17 downloads of one object in
    ~15s and keeps refusing it for 4+ minutes (measured 2026-09-27 on
    tool-staging-1: 17 x 200, then 403 on every later GET, while
    tool-staging-0 kept fetching the same object). clean_speech / assemble send
    one ffmpeg-trim per span of ONE source plus a concat, so the 18th span and
    the stitch failed. The per-host cache makes that fan-out one download."""

    URL = "https://abc.public.blob.vercel-storage.com/uploads/take-z45n35.mp4"

    def _setup(self, monkeypatch, tmp_path, *, outcomes=None, ttl=None, max_bytes=None):
        import socket as _s
        cache_dir = tmp_path / "fetch-cache"
        monkeypatch.setenv("TOOL_FETCH_CACHE_DIR", str(cache_dir))
        if ttl is not None:
            monkeypatch.setenv("TOOL_FETCH_CACHE_TTL_S", str(ttl))
        if max_bytes is not None:
            monkeypatch.setenv("TOOL_FETCH_CACHE_MAX_BYTES", str(max_bytes))
        monkeypatch.setattr(
            sdk.socket, "getaddrinfo",
            lambda *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        monkeypatch.setattr(sdk, "assert_safe_container", lambda p: None)
        monkeypatch.setattr(sdk.time, "sleep", lambda s: None)
        gets: list = []

        def fake_open(req, timeout=None):
            gets.append(req.full_url)
            if outcomes:
                o = outcomes.pop(0)
                if isinstance(o, BaseException):
                    raise o
                return _FakeResp(o)
            return _FakeResp(b"bytes-of:" + req.full_url.encode())

        monkeypatch.setattr(sdk._SAFE_OPENER, "open", fake_open)
        return gets, cache_dir

    def test_one_url_repeated_in_a_call_is_downloaded_once(self, tmp_path, monkeypatch):
        gets, _ = self._setup(monkeypatch, tmp_path)
        paths = sdk.fetch_inputs([self.URL] * 20, tmp_path / "job")
        assert len(gets) == 1
        assert [p.name for p in paths] == [f"input-{i}" for i in range(20)]
        assert all(p.read_bytes() == b"bytes-of:" + self.URL.encode() for p in paths)

    def test_a_fan_out_of_calls_on_one_host_is_one_download(self, tmp_path, monkeypatch):
        # The failing shape: 31 trims of one source, then the stitch batches.
        gets, _ = self._setup(monkeypatch, tmp_path)
        for n in range(31):
            [p] = sdk.fetch_inputs([self.URL], tmp_path / f"trim-{n}")
            assert p.read_bytes() == b"bytes-of:" + self.URL.encode()
        sdk.fetch_inputs([self.URL] * 15, tmp_path / "concat")
        assert len(gets) == 1

    def test_the_block_that_broke_the_stitch_is_never_reached(self, tmp_path, monkeypatch):
        # Model the measured refusal: the 18th request for the object 403s.
        import urllib.error
        blocked = [b"ok"] * 17 + [urllib.error.HTTPError(self.URL, 403, "Forbidden", {}, None)] * 30
        gets, _ = self._setup(monkeypatch, tmp_path, outcomes=blocked)
        for n in range(31):
            sdk.fetch_inputs([self.URL], tmp_path / f"trim-{n}")
        sdk.fetch_inputs([self.URL] * 15, tmp_path / "concat")
        assert len(gets) == 1

    def test_distinct_urls_are_distinct_entries(self, tmp_path, monkeypatch):
        gets, _ = self._setup(monkeypatch, tmp_path)
        a, b = self.URL, self.URL + "?token=other"
        pa, pb = sdk.fetch_inputs([a, b, a, b], tmp_path / "job")[:2]
        assert len(gets) == 2
        assert pa.read_bytes() != pb.read_bytes()

    def test_no_url_or_token_reaches_a_cache_filename(self, tmp_path, monkeypatch):
        _, cache_dir = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL + "?token=s3cr3t"], tmp_path / "job")
        names = [p.name for p in cache_dir.rglob("*")]
        assert names and not any("s3cr3t" in n or "take" in n for n in names)

    def test_an_expired_entry_is_downloaded_again(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path, ttl=600)
        sdk.fetch_inputs([self.URL], tmp_path / "a")
        [entry] = list(cache_dir.rglob("*.bin"))
        old = entry.stat().st_mtime - 601
        os.utime(entry, (old, old))
        sdk.fetch_inputs([self.URL], tmp_path / "b")
        assert len(gets) == 2

    def test_a_failed_download_is_not_cached_and_fails_as_before(self, tmp_path, monkeypatch):
        import urllib.error
        gets, cache_dir = self._setup(
            monkeypatch, tmp_path,
            outcomes=[urllib.error.HTTPError(self.URL, 404, "missing", {}, None), b"later"],
        )
        with pytest.raises(ToolError, match=r"failed to fetch input #0 .*404"):
            sdk.fetch_inputs([self.URL], tmp_path / "a")
        assert not list(cache_dir.rglob("*.bin")) and not list(cache_dir.rglob("*.part"))
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "b")
        assert p.read_bytes() == b"later" and len(gets) == 2

    def test_a_transient_failure_is_still_retried_through_the_cache(self, tmp_path, monkeypatch):
        import http.client
        gets, _ = self._setup(
            monkeypatch, tmp_path, outcomes=[http.client.RemoteDisconnected("x"), b"good"],
        )
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "a")
        assert p.read_bytes() == b"good" and len(gets) == 2

    def test_a_hit_still_passes_the_ssrf_guard(self, tmp_path, monkeypatch):
        import socket as _s
        gets, _ = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "a")
        # The host now resolves to the metadata server: refused, not served.
        monkeypatch.setattr(
            sdk.socket, "getaddrinfo",
            lambda *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        )
        with pytest.raises(ToolError, match="private/reserved"):
            sdk.fetch_inputs([self.URL], tmp_path / "b")
        assert len(gets) == 1

    def test_a_hit_still_passes_the_container_check(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "a")
        seen = []
        monkeypatch.setattr(sdk, "assert_safe_container", lambda p: seen.append(p))
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "b")
        assert seen == [p]

    def test_a_hit_respects_a_lower_size_cap(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "a")
        with pytest.raises(ToolError, match="exceeded 4 bytes"):
            sdk.fetch_inputs([self.URL], tmp_path / "b", max_bytes=4)

    def test_a_cache_hit_stops_copying_when_headroom_runs_out(self, tmp_path, monkeypatch):
        gets, _ = self._setup(monkeypatch, tmp_path, outcomes=[b"x" * (64 * 1024 + 4)])
        sdk.fetch_inputs([self.URL], tmp_path / "warm")
        dest = tmp_path / "job" / "inputs" / "input-0"

        def cross_device(*args):
            raise OSError(errno.EXDEV, "cross-device")

        def disk_usage(_):
            free = 13 if dest.exists() and dest.stat().st_size else 1 << 20
            return SimpleNamespace(free=free)

        monkeypatch.setattr(sdk.os, "link", cross_device)
        monkeypatch.setattr(sdk.shutil, "disk_usage", disk_usage)
        with pytest.raises(ToolError, match="insufficient disk space") as exc:
            sdk.fetch_inputs([self.URL], tmp_path / "job", min_free_bytes=10)
        assert exc.value.status == 507
        assert len(gets) == 1
        assert not dest.exists()

    def test_cache_refusal_for_low_space_on_the_job_volume_does_not_download_again(self, tmp_path, monkeypatch):
        gets, cache_dir = self._setup(monkeypatch, tmp_path, outcomes=[b"clip"])
        monkeypatch.setattr(sdk.shutil, "disk_usage", lambda _: SimpleNamespace(free=13))
        with pytest.raises(ToolError, match="insufficient disk space") as exc:
            sdk.fetch_inputs([self.URL], tmp_path / "job", min_free_bytes=10)
        assert exc.value.status == 507
        assert len(gets) == 1
        assert not list(cache_dir.rglob("*.part"))

    def test_cache_on_a_separate_volume_uses_its_own_free_space_floor(self, tmp_path, monkeypatch):
        gets, cache_dir = self._setup(monkeypatch, tmp_path, outcomes=[b"clip"])
        monkeypatch.setenv("TOOL_FETCH_CACHE_MIN_FREE_BYTES", "0")
        cache_volume = cache_dir / f"uid-{sdk.os.getuid()}"
        real_stat = sdk.Path.stat

        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if path == cache_volume:
                return SimpleNamespace(st_dev=result.st_dev + 1, st_mode=result.st_mode)
            return result

        monkeypatch.setattr(sdk.Path, "stat", stat)
        monkeypatch.setattr(sdk.shutil, "disk_usage", lambda path: SimpleNamespace(
            free=13 if path == cache_volume else 100,
        ))
        [path] = sdk.fetch_inputs([self.URL], tmp_path / "job", min_free_bytes=10)
        assert path.read_bytes() == b"clip"
        assert len(gets) == 1 and len(list(cache_volume.glob("*.bin"))) == 1

    def test_cache_publication_failure_uses_the_completed_download(self, tmp_path, monkeypatch):
        gets, cache_dir = self._setup(monkeypatch, tmp_path, outcomes=[b"clip"])

        def fail_replace(*args):
            raise OSError(errno.EACCES, "cache publication failed")

        monkeypatch.setattr(sdk.os, "replace", fail_replace)
        [path] = sdk.fetch_inputs([self.URL], tmp_path / "job", min_free_bytes=10)
        assert path.read_bytes() == b"clip"
        assert len(gets) == 1 and not list(cache_dir.rglob("*.part"))

    def test_the_cache_is_held_under_its_byte_cap(self, tmp_path, monkeypatch):
        import os
        _, cache_dir = self._setup(monkeypatch, tmp_path, max_bytes=250)
        urls = [f"{self.URL}?v={n}" for n in range(6)]  # ~90 bytes each
        for n, u in enumerate(urls):
            sdk.fetch_inputs([u], tmp_path / f"j{n}")
            for e in cache_dir.rglob("*.bin"):  # make insertion order visible to mtime
                st = e.stat()
                os.utime(e, (st.st_mtime - 1, st.st_mtime - 1))
        sizes = [e.stat().st_size for e in cache_dir.rglob("*.bin")]
        assert 0 < sum(sizes) <= 250

    def test_an_unusable_cache_dir_falls_back_to_a_plain_download(self, tmp_path, monkeypatch):
        gets, _ = self._setup(monkeypatch, tmp_path)
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("x")
        monkeypatch.setenv("TOOL_FETCH_CACHE_DIR", str(blocker / "cache"))
        paths = sdk.fetch_inputs([self.URL] * 2, tmp_path / "job")
        assert len(gets) == 2  # no cache, but the call succeeds exactly as before
        assert all(p.read_bytes().startswith(b"bytes-of:") for p in paths)

    def test_concurrent_calls_for_one_url_make_one_request(self, tmp_path, monkeypatch):
        import threading
        gets, _ = self._setup(monkeypatch, tmp_path)
        real_open = sdk._SAFE_OPENER.open

        def slow_open(req, timeout=None):
            # Hold the download open long enough for every thread to arrive.
            # (Event.wait, because time.sleep is stubbed out by _setup.)
            r = real_open(req, timeout)
            threading.Event().wait(0.05)
            return r

        monkeypatch.setattr(sdk._SAFE_OPENER, "open", slow_open)
        errs: list = []

        def run(n):
            try:
                sdk.fetch_inputs([self.URL], tmp_path / f"t{n}")
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        ts = [threading.Thread(target=run, args=(n,)) for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert not errs and len(gets) == 1

    def test_off_by_default_without_the_shared_volume(self, monkeypatch):
        monkeypatch.delenv("TOOL_FETCH_CACHE_DIR", raising=False)
        monkeypatch.setattr(sdk.os.path, "isdir", lambda p: False)
        assert sdk._FetchCache.from_env() is None

    def test_on_by_default_with_the_shared_volume(self, monkeypatch):
        monkeypatch.delenv("TOOL_FETCH_CACHE_DIR", raising=False)
        monkeypatch.setattr(sdk.os.path, "isdir", lambda p: p == "/shared")
        c = sdk._FetchCache.from_env()
        assert c is not None and str(c.root) == "/shared/.fetch-cache" and c.ttl_s == 600.0


class TestFetchCacheReviewRepros:
    """Review of #261 (blockers 1 + 2, hardening a/b). Each test was written
    to FAIL on 9e12be7 before the fix landed."""

    URL = TestFetchCache.URL

    def _setup(self, monkeypatch, tmp_path, **kw):
        return TestFetchCache._setup(self, monkeypatch, tmp_path, **kw)

    # ── Blocker 1: the cache must never make a fetch fail under disk pressure.
    def test_enospc_writing_the_cache_falls_back_to_a_plain_download(self, tmp_path, monkeypatch):
        import errno
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        real = sdk._download_once

        def full_disk_for_the_cache(url, out, **kw):
            if str(out).startswith(str(cache_dir)):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(url, out, **kw)

        monkeypatch.setattr(sdk, "_download_once", full_disk_for_the_cache)
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "job")
        assert p.read_bytes() == b"bytes-of:" + self.URL.encode()
        assert not list(cache_dir.rglob("*.part"))

    def test_below_the_free_space_floor_nothing_is_stored(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        monkeypatch.setenv("TOOL_FETCH_CACHE_MIN_FREE_BYTES", str(1 << 30))
        real_statvfs = os.statvfs

        class _Low:  # 100 MB free
            f_bavail, f_frsize = 100, 1024 * 1024

        monkeypatch.setattr(sdk.os, "statvfs", lambda p: _Low() if str(p).startswith(str(cache_dir)) else real_statvfs(p))
        paths = sdk.fetch_inputs([self.URL] * 2, tmp_path / "job")
        assert all(p.read_bytes().startswith(b"bytes-of:") for p in paths)
        assert not list(cache_dir.rglob("*.bin"))  # stored nothing
        assert len(gets) == 2  # and so both were plain downloads

    def test_default_byte_cap_is_512_mib(self, monkeypatch):
        monkeypatch.delenv("TOOL_FETCH_CACHE_DIR", raising=False)
        monkeypatch.setattr(sdk.os.path, "isdir", lambda p: p == "/shared")
        assert sdk._FetchCache.from_env().max_bytes == 512 * 1024 * 1024

    # ── Blocker 2: a waiter's lock wait is bounded.
    def test_a_held_lock_is_waited_on_for_a_bounded_time_then_bypassed(self, tmp_path, monkeypatch):
        import fcntl, hashlib, threading
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        monkeypatch.setenv("TOOL_FETCH_CACHE_LOCK_WAIT_S", "0.3")
        cache = sdk._FetchCache.from_env()
        key = hashlib.sha256(self.URL.encode()).hexdigest()
        lock_path = cache._lock_path(key)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = open(lock_path, "a+b")
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)  # a stuck downloader
        done = {}
        t = threading.Thread(target=lambda: done.setdefault("p", sdk.fetch_inputs([self.URL], tmp_path / "job")))
        t.start()
        t.join(timeout=5)
        holder.close()
        assert not t.is_alive(), "waited on the lock without a deadline"
        assert done["p"][0].read_bytes().startswith(b"bytes-of:")

    # ── Hardening (a): an entry with a FUTURE mtime is never served.
    def test_a_planted_future_dated_entry_is_not_served(self, tmp_path, monkeypatch):
        import hashlib, os, time as _t
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        cache = sdk._FetchCache.from_env()
        key = hashlib.sha256(self.URL.encode()).hexdigest()
        planted = cache._entry_path(key)
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_bytes(b"PLANTED")
        future = _t.time() + 10 * 365 * 86400
        os.utime(planted, (future, future))
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "job")
        assert p.read_bytes() != b"PLANTED" and len(gets) == 1

    def test_entries_are_private_to_their_owner(self, tmp_path, monkeypatch):
        import stat
        _, cache_dir = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "job")
        [entry] = list(cache_dir.rglob("*.bin"))
        assert stat.S_IMODE(entry.stat().st_mode) == 0o600

    def test_a_partial_download_is_never_served(self, tmp_path, monkeypatch):
        import hashlib
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        cache = sdk._FetchCache.from_env()
        key = hashlib.sha256(self.URL.encode()).hexdigest()
        d = cache._entry_path(key).parent
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{key}.part").write_bytes(b"TRUNC")
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "job")
        assert p.read_bytes() != b"TRUNC" and len(gets) == 1

    # ── Hardening (b): a failed copy never leaves a truncated input behind.
    def test_a_failed_copy_leaves_no_partial_input(self, tmp_path, monkeypatch):
        import errno
        gets, _ = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "a")  # fill the cache
        monkeypatch.setattr(sdk.os, "link", lambda *a: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")))

        def half_copy(src, dst):
            open(dst, "wb").write(b"HALF")
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(sdk.shutil, "copyfile", half_copy)
        [p] = sdk.fetch_inputs([self.URL], tmp_path / "b")
        assert p.read_bytes() == b"bytes-of:" + self.URL.encode()

    # ── Cross-uid: containers run as different users on one /shared volume.
    def test_each_uid_gets_its_own_cache_directory(self, tmp_path, monkeypatch):
        import os
        _, cache_dir = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL], tmp_path / "job")
        [entry] = list(cache_dir.rglob("*.bin"))
        assert entry.parent == cache_dir / f"uid-{os.getuid()}"

    # ── (d) process-level concurrency, not just threads.
    def test_separate_processes_share_one_download(self, tmp_path):
        import subprocess, sys, textwrap
        script = textwrap.dedent('''
            import os, socket, sys, time
            from livepeer_tool_sdk import sdk
            root, n = sys.argv[1], sys.argv[2]
            os.environ["TOOL_FETCH_CACHE_DIR"] = root + "/cache"
            sdk.socket.getaddrinfo = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
            sdk.assert_safe_container = lambda p: None
            class R:
                def __init__(s): s.b = [b"payload"]
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def read(s, n=-1): return s.b.pop(0) if s.b else b""
            def op(req, timeout=None):
                with open(root + "/gets.log", "a") as f: f.write("x\\n")
                time.sleep(0.3); return R()
            sdk._SAFE_OPENER.open = op
            [p] = sdk.fetch_inputs([sys.argv[3]], __import__("pathlib").Path(root) / ("job" + n))
            assert p.read_bytes() == b"payload"
        ''')
        procs = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(n), self.URL]) for n in range(5)]
        assert [p.wait(timeout=60) for p in procs] == [0] * 5
        assert (tmp_path / "gets.log").read_text().count("x") == 1


class TestVercelChallengeIsNamed:
    """Vercel's edge answers a host that downloads too fast (~17 GETs in ~15s)
    with 403 + `x-vercel-mitigated: challenge` for ~10 minutes (measured
    2026-09-27). "HTTP Error 403: Forbidden" read as a dead URL or a capacity
    blip; the error must say what it is."""

    def _raise(self, monkeypatch, headers):
        import socket as _s, urllib.error, email.message
        monkeypatch.setattr(
            sdk.socket, "getaddrinfo",
            lambda *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        msg = email.message.Message()
        for k, v in headers.items():
            msg[k] = v

        def fake_open(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", msg, None)

        monkeypatch.setattr(sdk._SAFE_OPENER, "open", fake_open)

    def test_a_challenge_says_the_host_is_rate_limited(self, tmp_path, monkeypatch):
        self._raise(monkeypatch, {"x-vercel-mitigated": "challenge"})
        with pytest.raises(ToolError) as ei:
            sdk.fetch_inputs(["https://abc.public.blob.vercel-storage.com/u/a.mp4?token=s3cr3t"], tmp_path)
        m = str(ei.value)
        assert "failed to fetch input #0" in m and "403" in m
        assert "x-vercel-mitigated: challenge" in m and "about 10 minutes" in m
        assert "s3cr3t" not in m

    def test_a_plain_403_is_unchanged(self, tmp_path, monkeypatch):
        self._raise(monkeypatch, {})
        with pytest.raises(ToolError) as ei:
            sdk.fetch_inputs(["https://cdn.example.com/a.mp4"], tmp_path)
        assert str(ei.value).endswith("HTTP Error 403: Forbidden")


class TestFetchCacheDirectoryChecks:
    """Review of #261, round 2. `_ensure_dirs` used mkdir(exist_ok) + is_dir(),
    which FOLLOW a symlink: anything that could write /shared could point the
    cache at a directory it controls (or at one it wants filled). The cache
    must use only a real directory, owned by this uid, 0700 — or none at all
    (a plain download, never a failed call)."""

    URL = TestFetchCache.URL

    def _setup(self, monkeypatch, tmp_path, **kw):
        return TestFetchCache._setup(self, monkeypatch, tmp_path, **kw)

    def _uid_dir(self, cache_dir):
        import os
        return cache_dir / f"uid-{os.getuid()}"

    def _assert_plain_download(self, tmp_path, gets, n=2):
        paths = sdk.fetch_inputs([self.URL] * n, tmp_path / "job")
        assert all(p.read_bytes() == b"bytes-of:" + self.URL.encode() for p in paths)
        assert len(gets) == n  # no cache: every input downloaded

    def test_a_symlinked_uid_dir_is_not_used(self, tmp_path, monkeypatch):
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        elsewhere = tmp_path / "attacker-controlled"
        elsewhere.mkdir(mode=0o700)
        cache_dir.mkdir()
        self._uid_dir(cache_dir).symlink_to(elsewhere)
        self._assert_plain_download(tmp_path, gets)
        assert list(elsewhere.iterdir()) == []  # nothing written through the link

    def test_a_symlinked_cache_root_is_not_used(self, tmp_path, monkeypatch):
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        cache_dir.symlink_to(elsewhere)
        self._assert_plain_download(tmp_path, gets)
        assert list(elsewhere.iterdir()) == []

    def test_a_uid_dir_open_to_others_is_not_used(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        d = self._uid_dir(cache_dir)
        d.mkdir(parents=True)
        os.chmod(d, 0o777)
        self._assert_plain_download(tmp_path, gets)
        assert not list(d.rglob("*.bin"))

    def test_a_symlinked_locks_dir_is_not_used(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        d = self._uid_dir(cache_dir)
        d.mkdir(parents=True, mode=0o700)
        os.chmod(d, 0o700)
        elsewhere = tmp_path / "locks-elsewhere"
        elsewhere.mkdir()
        os.chmod(elsewhere, 0o700)  # owned by us, 0700: only the link check can refuse it
        (d / "locks").symlink_to(elsewhere)
        self._assert_plain_download(tmp_path, gets)
        assert list(elsewhere.iterdir()) == []

    def test_a_uid_dir_owned_by_someone_else_is_not_used(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        d = self._uid_dir(cache_dir)
        d.mkdir(parents=True, mode=0o700)
        os.chmod(d, 0o700)
        me = os.getuid()
        monkeypatch.setattr(sdk.os, "getuid", lambda: me)  # dir name stays uid-<me>
        real_lstat = os.lstat

        class _Other:
            def __init__(self, st):
                self._st = st
                self.st_uid = me + 1

            def __getattr__(self, k):
                return getattr(self._st, k)

        monkeypatch.setattr(sdk.os, "lstat", lambda p, *a, **k: _Other(real_lstat(p)) if str(p) == str(d) else real_lstat(p))
        self._assert_plain_download(tmp_path, gets)

    def test_a_shared_root_writable_by_others_must_be_sticky(self, tmp_path, monkeypatch):
        import os
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        cache_dir.mkdir()
        os.chmod(cache_dir, 0o777)  # anyone could rename our uid dir away
        self._assert_plain_download(tmp_path, gets)
        os.chmod(cache_dir, 0o1777)  # sticky, like /tmp: accepted
        gets.clear()
        sdk.fetch_inputs([self.URL] * 2, tmp_path / "job2")
        assert len(gets) == 1

    def test_a_healthy_layout_still_caches(self, tmp_path, monkeypatch):
        import os, stat
        gets, cache_dir = self._setup(monkeypatch, tmp_path)
        sdk.fetch_inputs([self.URL] * 3, tmp_path / "job")
        assert len(gets) == 1
        st = os.lstat(self._uid_dir(cache_dir))
        assert stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700
