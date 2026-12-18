# livepeer-tool-ffmpeg

Runs FFmpeg media tools. See the [example capability definitions](../tool-app/capabilities.example.json)
for the names to register with the Livepeer tool adapter.

## Build and test

From the repository root, build using this directory and its nested tool SDK:

```bash
docker build -t tool-ffmpeg tool-ffmpeg
```

For a local install, put `ffmpeg` and `ffprobe` on your PATH and run this from
the repository root. The worker requires `livepeer-tool-sdk>=0.1.3`, which
is bundled in this checkout.

```bash
python -m pip install ./tool-ffmpeg/tool-sdk ./tool-ffmpeg
```

For local tests, from this directory:

```bash
python -m pip install -e './tool-sdk[test]' -e '.[test]' numpy Pillow
python -m pytest -q --import-mode=importlib
```

## Tool contract

The adapter sends `POST /run/<capability>` with `params`, a shared-volume `work_dir`,
and `auth`. On success the tool returns `output`, `_output_abs_path`, and `metadata`;
errors return `{ "error": "...", "hint": "..." }` with a non-200 status. The internal
output-file contract is unchanged: the adapter retains the file for the session and
returns a `data.artifacts` manifest. The client SDK downloads and uploads it to its
private bucket. Neither ffmpeg nor the adapter needs GCP credentials. See the
[adapter contract and public-orchestrator setup](../tool-app/README.md).

Subtitle rendering also uses Noto Sans CJK fonts. The Dockerfile installs these dependencies.

The worker runs up to four jobs at a time. Set `FFMPEG_MAX_CONCURRENT_JOBS` to
change the limit. Jobs time out after 1200 seconds, including time waiting for a
slot. A shorter adapter timeout takes precedence. If the adapter disconnects, the
worker cancels the job and its child processes.

Keep the worker on the adapter's private container network. The worker trusts the adapter
to set the job directory. Mount only a dedicated work volume at `/shared`.

## Export an animated GIF

In async Python code with a reserved `ffmpeg-export` session, pass an HTTPS
video URL as `source_url` and submit the options with the Python Gateway SDK:

```python
from livepeer_gateway import call_runner

await call_runner(
    f"{session.app_url.rstrip('/')}/ffmpeg-export",
    payload={"video_url": source_url, "preset": "gif", "gif_fps": 10, "gif_max_side": 640},
)
```

`gif_fps` accepts integers from 1 to 50 (default 15). `gif_max_side` caps the
longer output side in pixels and accepts integers from 1 to 1920 (default 480).
Send `/heartbeat` while polling `/result` and downloading the `image/gif`
artifact, then release the session. See [Sessions and artifacts](../runtime-app/README.md#sessions-and-artifacts).

## Render limits

The worker checks numeric types and bounds before fetching media. Send integer
fields as JSON integers, such as `"fps": 30`. A decimal such as `"fps": 30.0`
returns HTTP 400. Omit optional numeric fields when unused.

- Ken Burns requires even dimensions. Width × height × frame count must be at
  most 3840 × 2160 × 900. The frame count is duration × fps, rounded to an integer.
- GIF export stops at 128 MiB. The two passes share a budget of 3840 × 2160 ×
  900 pixels across all frames. For longer clips, lower `gif_fps` or
  `gif_max_side` to fit the render budget.
- A grid canvas, including gaps and blank tiles, may contain at most
  4096 × 2160 pixels. Backgrounds accept FFmpeg color names or RGB/RGBA hex
  values, with optional `@alpha` as a decimal from 0 to 1 or a hex byte from
  `0x00` to `0xff`.
- Audio mix delays are limited to 30 minutes per track. Audio arrange output
  is limited to 30 minutes, and segment starts must remain below that limit
  when rounded to milliseconds.
- Animated WebP preserves the display aspect ratio within 4096 pixels per side
  and 4096 × 2160 pixels per frame. Each artifact is limited to 128 MiB.
