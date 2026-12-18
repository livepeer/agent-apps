# livepeer-tool-sdk

Author-side helpers for [Livepeer tool capabilities](../README.md). Decorate a handler with `@tool(...)`
and dispatch it with `ToolApp` to validate output paths and use the standard error format.

## Quick start

```python
from livepeer_tool_sdk import tool, ToolApp

@tool("hello-world", schema={"name": {"type": "string", "default": "world"}})
def hello(params, work_dir, auth):
    out = work_dir / "out.txt"
    out.write_text(f"hello, {params.get('name', 'world')}\n")
    return {"output": "out.txt"}

app = ToolApp()  # picks up all @tool-decorated functions
```

The [FFmpeg worker](../README.md) wraps `ToolApp` with a FastAPI server. The
[tool adapter](../../tool-app/README.md) registers those tools with the orchestrator.
To run the SDK tests from this directory:

```bash
python -m pip install -e '.[test]'
python -m pytest -q
```

## Helpers (`livepeer_tool_sdk.sdk`)

- `validate_url(url)` — SSRF guard for HTTPS URLs. Blocks private, link-local, and metadata IPs.
- `fetch_inputs(urls, work_dir, *, max_bytes, timeout_s)` — download every URL into `work_dir/inputs/`. Returns local paths. HTTPS downloads connect directly to validated addresses for the initial URL and each redirect, bypassing environment proxy settings. Defaults to 500 MB max payload, 60 s read timeout.
  - On a tool host (where `/shared` exists), downloads go through a per-host cache in `/shared/.fetch-cache/uid-<uid>/`. Every tool container runs as uid 1000, so they all share `uid-1000/`: `/shared` is one trust domain, and the per-uid layout is not isolation between containers. The cache uses only real (non-symlink) directories owned by its uid with mode 0700, under a root that must be sticky if others can write it; otherwise it logs `fetch cache unavailable` and downloads uncached. Each URL is downloaded once per host and reused for `TOOL_FETCH_CACHE_TTL_S` (default 600 s).
    - Why: Vercel's edge answers a host that makes about 17 downloads in about 15 s with `403` + `x-vercel-mitigated: challenge`, for about 10 minutes and for every object behind it. A span fan-out (one trim per span, then a concat) reaches that. The cache fixes N fetches of one object, not a burst of 17+ *distinct* objects.
    - Limits: at most `TOOL_FETCH_CACHE_MAX_BYTES` (512 MiB); nothing is stored while free disk is under `TOOL_FETCH_CACHE_MIN_FREE_BYTES` (1 GiB); a caller waits at most `TOOL_FETCH_CACHE_LOCK_WAIT_S` (30 s) for another download of the same URL, then fetches it itself.
    - Any cache failure falls back to a plain download. `TOOL_FETCH_CACHE_DIR=""` turns the cache off.
    - Inputs are hard-linked from the cache, so a tool must never modify an input file in place. A signed URL can be served for up to the TTL after its own expiry.
    - A `403` carrying `x-vercel-mitigated` is reported as the CDN rate-limiting the host, not as a dead URL.
- `run_ffmpeg(args, *, timeout_s, max_file_bytes=None)` — runs FFmpeg and raises `ToolError` on failure, including stderr when available. On Linux and macOS, `max_file_bytes` optionally sets a per-file size limit on FFmpeg writes.
- `flat_concat_args(inputs, transition)` — convenience builder for the most common ffmpeg-concat invocation. Supports `cut`, `crossfade-300`, `fade-black`.

## Errors

Raise `ToolError(message, hint=..., status=...)` from inside your handler. The adapter packages it into the same `/inference` error envelope that fal-routed errors use, so storyboard renders tool failures and AI failures identically.

```python
from livepeer_tool_sdk import ToolError

if not params.get("source_url"):
    raise ToolError("animate requires source_url", status=400)
```

Status conventions: 400 for caller fault (bad params, unreachable input), 502 for upstream-tool failure (ffmpeg crashed, image read fail), 500 for anything else.

## Contract

Each handler:
- Receives `(params: dict, work_dir: Path, auth: dict)`.
- Reads input URLs from `params` using `sdk.fetch_inputs`, which validates the destination and redirects.
- Writes outputs into `work_dir`. The adapter serves them to the client while its session is active.
- Returns `{"output": "<relative-path>", "metadata": {...}}`. The output path must resolve inside `work_dir` — the SDK validates this before responding to the adapter.

## License

Apache-2.0.
