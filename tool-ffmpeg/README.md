# livepeer-tool-ffmpeg

Runs FFmpeg media tools. See the [example capability definitions](../tool-app/capabilities.example.json)
for the names to register with the Livepeer tool adapter.

## Build and test

From the repository root, build using this directory and its nested tool SDK:

```bash
docker build -t tool-ffmpeg tool-ffmpeg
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

Install `ffmpeg` and `ffprobe` on your PATH for local rendering tests. Subtitle rendering also
uses Noto Sans CJK fonts. The Dockerfile installs these dependencies.

The worker runs up to four jobs at a time. Set `FFMPEG_MAX_CONCURRENT_JOBS` to
change the limit. Jobs time out after 1200 seconds, including time waiting for a
slot. A shorter adapter timeout takes precedence. If the adapter disconnects, the
worker cancels the job and its child processes.

Keep the worker on the adapter's private container network. The worker trusts the adapter
to set the job directory. Mount only a dedicated work volume at `/shared`.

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
