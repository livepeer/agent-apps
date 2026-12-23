"""FastAPI dispatch tests through the /run HTTP contract."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from livepeer_tool_ffmpeg import server, tools, worker
from livepeer_tool_sdk import ToolError, sdk


@pytest.fixture
def inline_worker(monkeypatch):
    # Run the worker entry point in-process so test doubles and caplog apply.
    async def run(_argv, payload, _timeout, *, stderr):
        stdout = io.StringIO()
        with patch("sys.stdin", io.StringIO(payload.decode())), redirect_stdout(stdout), \
             patch.object(worker.signal, "signal"):
            worker.main()
        return 0, stdout.getvalue().encode()

    monkeypatch.setattr(server.supervise, "run", run)


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    j = resp.json()
    assert j["status"] == "ok"
    assert "ffmpeg-concat" in j["tools"]


def test_tools_manifest(client):
    resp = client.get("/tools")
    assert resp.status_code == 200
    j = resp.json()
    names = [t["name"] for t in j["tools"]]
    assert "ffmpeg-concat" in names


def test_run_unknown_capability_returns_404(client):
    resp = client.post(
        "/run/no-such-tool",
        json={"params": {}, "work_dir": "/tmp/x", "auth": {}},
    )
    assert resp.status_code == 404
    assert "unknown tool" in resp.json()["error"]


def test_run_invalid_json_returns_400(client):
    resp = client.post(
        "/run/ffmpeg-concat",
        content="not json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400


def test_run_validation_error_returns_400(client):
    """Invalid params (0 clips, min is 1) should surface as 400."""
    resp = client.post(
        "/run/ffmpeg-concat",
        json={
            "params": {"clips": []},
            "work_dir": "/tmp/test-validation",
            "auth": {},
        },
    )
    assert resp.status_code == 400
    body = resp.json()
    assert "0 items" in body["error"]


@pytest.fixture
def reframe_tool():
    return next(tool for tool in server.tool_app.tools if tool.name == "ffmpeg-reframe")


@pytest.mark.parametrize(
    "params,error",
    [
        ({"aspect": "16/9"}, "positive integer W:H ratio"),
        ({"aspect": "7:0"}, "positive integer W:H ratio"),
        ({"aspect": "7:5,crop=2:2"}, "positive integer W:H ratio"),
        ({"aspect": "7:5", "fill": "pad"}, "require crop fill"),
        ({"aspect": "7:5", "fill": "blur"}, "require crop fill"),
        ({"fill": "stretch"}, "must be one of"),
        ({"width": 704}, "send both"),
        ({"height": 400}, "send both"),
        ({"width": 704, "height": 401}, "even integers"),
        ({"width": 16386, "height": 400}, "at most 16384"),
        ({"width": 704, "height": 400, "aspect": "7:5"}, "instead of 'aspect'"),
        ({"width": 704, "height": 400, "fill": "blur"}, "with crop fill"),
    ],
)
def test_reframe_invalid_target_is_rejected_before_handler(tmp_path, client, inline_worker, reframe_tool, params, error):
    params = {"source_url": "https://e/in.mp4", **params}
    with pytest.raises(ToolError, match=error) as exc:
        reframe_tool.validate(params)
    assert exc.value.status == 400

    with patch.object(reframe_tool, "handler") as handler:
        response = client.post(
            "/run/ffmpeg-reframe",
            json={"params": params, "work_dir": str(tmp_path)},
        )
    assert response.status_code == 400, response.text
    assert error in response.json()["error"]
    handler.assert_not_called()


@pytest.mark.parametrize("params", [
    {},
    {"fill": "pad"},
    {"aspect": "16:9", "fill": "pad"},
    {"aspect": "4:3", "fill": "blur"},
    {"video_url": "https://e/in.mp4", "aspect": "7:5"},
    {"url": "https://e/in.mp4", "width": 704, "height": 400},
])
def test_reframe_sdk_accepts_valid_targets(reframe_tool, params):
    reframe_tool.validate(params)


@pytest.mark.parametrize("queued", [False, True])
def test_run_enforces_adapter_deadline(tmp_path, client, monkeypatch, queued):
    auth = {"bearer": "example"}
    calls = []

    async def slow_worker(capability, body):
        calls.append((capability, body["auth"]))
        await asyncio.sleep(3)
        return 200, {}

    monkeypatch.setattr(server, "_invoke", slow_worker)
    if queued:
        monkeypatch.setattr(server.app.state, "slots", asyncio.Semaphore(0))
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    response = client.post(
        "/run/ffmpeg-trim",
        json={"params": {}, "work_dir": str(work_dir), "auth": auth},
        headers={server.DEADLINE_HEADER: str(time.time() + 1)},
    )
    assert response.status_code == 504
    assert response.json() == {"error": "tool job timed out"}
    assert calls == ([] if queued else [("ffmpeg-trim", auth)])
    assert list(tmp_path.iterdir()) == [work_dir]


def test_concat_does_not_log_raw_fetch_errors(tmp_path, client, inline_worker, caplog):
    with patch.object(sdk, "fetch_inputs", side_effect=ToolError("upstream path ?sig=sample-token", status=400)):
        resp = client.post(
            "/run/ffmpeg-concat",
            json={"params": {"clips": ["https://example.com/clip"]}, "work_dir": str(tmp_path)},
        )
    assert resp.status_code == 400
    assert "input staging failed" in caplog.text
    assert "sample-token" not in caplog.text


@pytest.mark.parametrize(
    "transition,count,cache,free,status,gets,checked",
    [
        ("cut", 2, False, 100, 200, 2, 2),
        ("cut", 3, False, 100, 400, 3, 2),
        ("cut", 3, True, 100, 400, 1, 2),
        ("cut", 2, False, 9, 507, 0, 0),
        ("cut", 2, False, 16, 507, 2, 1),  # only the first clip can be staged
        ("cut", 2, False, 30, 507, 2, 2),  # room for one output copy, but not two
        ("crossfade-300", 2, True, 26, 507, 1, 2),  # one stored clip, two in the output estimate
    ],
)
def test_concat_input_budget(tmp_path, client, inline_worker, monkeypatch, transition, count, cache, free, status, gets, checked):
    monkeypatch.setattr(tools, "_CONCAT_MAX_INPUT_BYTES", 8)
    monkeypatch.setattr(tools, "_CONCAT_MIN_FREE_BYTES", 10)
    monkeypatch.setenv("TOOL_FETCH_CACHE_DIR", str(tmp_path / "cache") if cache else "off")
    monkeypatch.setenv("TOOL_FETCH_CACHE_MIN_FREE_BYTES", "0")
    staged_inodes = []
    monkeypatch.setattr(sdk, "assert_safe_container", lambda path: staged_inodes.append(path.stat().st_ino))
    work_dir = tmp_path / "job"

    def disk_usage(_):
        files = [p.stat() for p in (work_dir / "inputs").glob("input-*")]
        staged = {file.st_ino: file.st_size for file in files}
        return SimpleNamespace(free=free - sum(staged.values()))

    monkeypatch.setattr(sdk.shutil, "disk_usage", disk_usage)
    requests = []

    def open_clip(req, **kwargs):
        requests.append(req.full_url)
        return io.BytesIO(b"clip")

    monkeypatch.setattr(sdk._SAFE_OPENER, "open", open_clip)

    def render(inputs, out, *_):
        assert [p.read_bytes() for p in inputs] == [b"clip"] * count
        out.write_bytes(b"x" * 1024)

    render_name = "_concat_cut" if transition == "cut" else "_concat_xfade"
    with patch.object(tools, render_name, side_effect=render) as concat:
        resp = client.post(
            "/run/ffmpeg-concat",
            json={"params": {"clips": ["https://93.184.216.34/clip"] * count, "transition": transition},
                  "work_dir": str(work_dir), "auth": {}},
        )
    assert resp.status_code == status, resp.text
    assert len(requests) == gets
    assert len(staged_inodes) == checked
    if cache:
        assert len(set(staged_inodes)) == 1
    if status == 200:
        concat.assert_called_once()
        body = resp.json()
        assert body["output"] == "out.mp4"
        assert body["_output_abs_path"] == str(work_dir / "out.mp4")
        assert body["metadata"]["clip_count"] == count
        assert body["metadata"]["format"] == "mp4"
    else:
        concat.assert_not_called()
        assert not (work_dir / "inputs").exists()
        assert ("total input limit" if status == 400 else "insufficient disk space") in resp.json()["error"]


@pytest.mark.parametrize(
    "total,free,status,gets",
    [
        # Managed 512 MiB /tmp tmpfs -> scaled 64 MiB reserve allows small clips.
        (512 * 1024**2, 512 * 1024**2, 200, 2),
        # Managed 512 MiB /tmp tmpfs still enforces the 64 MiB reserve before staging.
        (512 * 1024**2, 64 * 1024**2 - 1, 507, 0),
        # Managed 512 MiB /tmp tmpfs still enforces 64 MiB + 2 * staged_bytes before rendering
        # (2 x 4-byte clips -> 8 bytes staged, 16 bytes output estimate -> 24 bytes above reserve).
        (512 * 1024**2, 64 * 1024**2 + 23, 507, 2),
        (512 * 1024**2, 64 * 1024**2 + 24, 200, 2),
        # Large host disk (>= 8 GiB) preserves the full 1 GiB _CONCAT_MIN_FREE_BYTES reserve.
        (16 * 1024**3, 1024**3 - 1, 507, 0),
    ],
)
def test_concat_scales_free_space_floor_on_bounded_scratch(
    tmp_path, client, inline_worker, monkeypatch, total, free, status, gets
):
    monkeypatch.setenv("TOOL_FETCH_CACHE_DIR", "off")
    monkeypatch.setattr(sdk, "assert_safe_container", lambda path: None)
    work_dir = tmp_path / "job"

    def disk_usage(_):
        files = [p.stat() for p in (work_dir / "inputs").glob("input-*")] if (work_dir / "inputs").exists() else []
        staged = {file.st_ino: file.st_size for file in files}
        return SimpleNamespace(total=total, free=max(0, free - sum(staged.values())))

    monkeypatch.setattr(sdk.shutil, "disk_usage", disk_usage)
    requests = []

    def open_clip(req, **kwargs):
        requests.append(req.full_url)
        return io.BytesIO(b"clip")

    monkeypatch.setattr(sdk._SAFE_OPENER, "open", open_clip)

    def render(inputs, out, *_):
        assert [p.read_bytes() for p in inputs] == [b"clip", b"clip"]
        out.write_bytes(b"x" * 1024)

    with patch.object(tools, "_concat_cut", side_effect=render) as concat:
        resp = client.post(
            "/run/ffmpeg-concat",
            json={"params": {"clips": ["https://93.184.216.34/clip"] * 2, "transition": "cut"},
                  "work_dir": str(work_dir), "auth": {}},
        )
    assert resp.status_code == status, resp.text
    assert len(requests) == gets
    if status == 200:
        concat.assert_called_once()
    else:
        concat.assert_not_called()
        assert not (work_dir / "inputs").exists()
        assert "insufficient disk space" in resp.json()["error"]


@pytest.fixture
def media_calls(tmp_path, monkeypatch):
    # Install the stubs in the child running the normal worker entry point.
    program = """
import json
import sys
from pathlib import Path

from livepeer_tool_ffmpeg import tools, worker

calls = []

def fetch_inputs(urls, work_dir):
    calls.append(("fetch", urls))
    return [work_dir / "input.mp4"] * len(urls)

def probe_stream(*args, **kwargs):
    calls.append(("probe", None))
    return {"duration": 1, "audio_duration": 1, "has_audio": True}

def run_ffmpeg(args, *, timeout_s):
    calls.append(("ffmpeg", args))
    Path(args[-1]).write_bytes(b"x" * 2048)

def unexpected_subprocess(*args, **kwargs):
    calls.append(("subprocess", None))
    raise AssertionError("unexpected media subprocess")

tools.sdk.fetch_inputs = fetch_inputs
tools._probe_stream = probe_stream
tools.sdk.run_ffmpeg = run_ffmpeg
tools.subprocess.Popen = unexpected_subprocess
worker.main()
Path(sys.argv[1]).write_text(json.dumps(calls))
"""
    trace = tmp_path / "media-calls.json"
    monkeypatch.setattr(server, "_WORKER", [sys.executable, "-c", program, str(trace)])
    return trace


_MEDIA_URL = "https://x/input.mp4"


@pytest.mark.parametrize(("tool", "params", "error"), [
    ("kenburns", {"source_url": _MEDIA_URL, "fps": True}, "fps"),
    ("kenburns", {"source_url": _MEDIA_URL, "fps": 23.5}, "fps"),
    ("kenburns", {"source_url": _MEDIA_URL, "width": "640"}, "width"),
    ("kenburns", {"source_url": _MEDIA_URL, "width": 321}, "must be even"),
    ("kenburns", {"source_url": _MEDIA_URL, "duration_sec": 30.1}, "duration_sec"),
    ("kenburns", {"source_url": _MEDIA_URL, "width": 3840, "height": 2160,
                  "duration_sec": 30, "fps": 31}, "render is too large"),
    ("grid", {"items": [_MEDIA_URL] * 2, "tile_width": 63}, "tile_width"),
    ("grid", {"items": [_MEDIA_URL] * 16, "tile_width": 1920}, "canvas is too large"),
    ("grid", {"items": [_MEDIA_URL] * 3, "background": "black:color=white"}, "color"),
    ("grid", {"items": [_MEDIA_URL] * 3, "background": "notacolor"}, "color"),
    ("grid", {"items": [_MEDIA_URL] * 3, "background": "blac\u212A"}, "color"),
    ("grid", {"items": [_MEDIA_URL] * 3, "background": "black@1.1"}, "color"),
    ("grid", {"items": [_MEDIA_URL] * 3, "background": "0x123456@0." + "0" * 118 + "5"}, "color"),
    ("grid", {"items": [_MEDIA_URL] * 2, "background": "0X123456"}, "color"),
    ("loop", {"source_url": _MEDIA_URL, "target_duration_sec": float("inf")}, "target_duration_sec"),
    ("audio-mix", {"tracks": [{"url": _MEDIA_URL, "volume": float("nan")}]}, "tracks[0].volume"),
    ("audio-mix", {"tracks": [{"url": _MEDIA_URL, "delay_ms": 1_800_001}]}, "tracks[0].delay_ms"),
    ("audio-arrange", {"segments": [{"url": _MEDIA_URL, "at_s": 1799.9999}]}, "at_s"),
    ("overlay", {"base_url": _MEDIA_URL, "overlay_url": _MEDIA_URL,
                 "track": [{"t": float("-inf"), "x": 0, "y": 1}]}, "track[0].t"),
])
def test_invalid_params_rejected_before_media_work(tmp_path, client, media_calls, tool, params, error):
    resp = client.post(
        f"/run/ffmpeg-{tool}",
        content=json.dumps({"params": params, "work_dir": str(tmp_path)}),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400, resp.text
    assert error in resp.json()["error"]
    assert json.loads(media_calls.read_text()) == []


@pytest.mark.parametrize(("tool", "params"), [
    ("kenburns", {"source_url": _MEDIA_URL, "width": 3840, "height": 2160,
                  "duration_sec": 28.140625, "fps": 32}),
    ("kenburns", {"source_url": _MEDIA_URL, "duration_sec": 1, "fps": 12, "width": 320, "height": 320}),
    ("grid", {"items": [_MEDIA_URL] * 4, "tile_width": 1920, "gap_px": 64, "background": "#123456@0x80"}),
    ("grid", {"items": [_MEDIA_URL] * 3, "tile_width": 541, "background": "0x12345680"}),
    ("grid", {"items": [_MEDIA_URL] * 2, "background": "DarkSlateGray@0.5"}),
    ("grid", {"items": [_MEDIA_URL] * 2, "background": "0x123456@0." + "0" * 117 + "5"}),
    ("loop", {"source_url": _MEDIA_URL, "target_duration_sec": 600}),
    ("trim", {"video_url": _MEDIA_URL, "start_sec": 0, "duration_sec": 86_400}),
    ("audio-mix", {"tracks": [{"url": _MEDIA_URL}, {"url": _MEDIA_URL, "volume": 4, "delay_ms": 1_800_000}]}),
    ("audio-arrange", {"segments": [{"url": _MEDIA_URL, "at_s": 0}]}),
    ("overlay", {"base_url": _MEDIA_URL, "overlay_url": _MEDIA_URL, "track": [{"t": 0, "x": 0.5, "y": 1}]}),
    ("burn-subtitles", {"source_url": _MEDIA_URL,
                        "cues": [{"start_sec": 0, "end_sec": 1, "text": "Caption"}]}),
    ("denoise", {"source_url": _MEDIA_URL, "strength": 0}),
    ("denoise", {"source_url": _MEDIA_URL, "strength": 97}),
])
def test_valid_params_dispatch(tmp_path, client, media_calls, tool, params):
    resp = client.post(
        f"/run/ffmpeg-{tool}", json={"params": params, "work_dir": str(tmp_path)},
    )
    assert resp.status_code == 200, resp.text
    calls = json.loads(media_calls.read_text())
    activity = [name for name, _ in calls if name != "probe"]
    assert activity == ["fetch", "ffmpeg"]
    ffmpeg_args = next(args for name, args in calls if name == "ffmpeg")
    if tool == "kenburns":
        assert ffmpeg_args[ffmpeg_args.index("-frames:v") + 1] == str(round(
            params["duration_sec"] * params["fps"],
        ))
    if tool == "denoise":
        audio_filter = "anull" if params["strength"] == 0 else "afftdn=nr=97.0"
        assert ffmpeg_args[ffmpeg_args.index("-af") + 1] == audio_filter
