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
python -m pip install -e './tool-sdk[test]' -e '.[test]' Pillow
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

## Masked compositing and retiming

Send the following parameters to `ffmpeg-masked-composite` to retime one region
of a 191-frame shot while retaining the base's original timeline and audio.

```json
{
  "base_url": "https://example.com/base.mp4",
  "protection_mask_url": "https://example.com/protected-regions.mp4",
  "fps": 24,
  "total_frames": 191,
  "layers": [
    {
      "source_url": "https://example.com/replacement.mp4",
      "mask_url": "https://example.com/head-matte.mp4",
      "feather_px": 12,
      "easing": "ease_in_out",
      "interpolation": "optical_flow",
      "time_map": [
        {"output_frame": 62, "source_frame": 53},
        {"output_frame": 89, "source_frame": 74},
        {"output_frame": 131, "source_frame": 142},
        {"output_frame": 158, "source_frame": 165}
      ]
    }
  ]
}
```

- Align videos and mattes to the same canvas. Mattes can be still PNGs or
  timed videos. In a luma matte, white reveals and black hides. Set
  `mask_channel` or `protection_mask_channel` to `alpha` to use transparency.
- Each mapped layer appears from its first through its last anchor, inclusive.
  A layer without a map follows the base frame for frame at the base cadence.
  Moving layer mattes follow their source maps. The protection matte follows
  the output frames and restores the base over all layers, including feathered
  edges. Later layers render over earlier layers.
- Composite `fps` defaults to and must match the verified nominal base cadence.
  `total_frames` defaults to the base length and can trim it from frame zero.
  The base's first audio track stays synchronized with the output. The decoder
  honors an explicit input color matrix. It assumes BT.709 for untagged inputs
  with a side of at least 1280 pixels.

Use `ffmpeg-retime` with `source_url`, `time_map`, and optional `fps`,
`total_frames`, `easing` and `interpolation` for a video-only MP4. The time map
must cover the whole output, from frame zero to `total_frames - 1`. Omit
`total_frames` to derive it from the last anchor. Omit `fps` to use the source
rate when it is within the supported range.

Frame indices start at zero in display order. Output anchors increase strictly.
Source anchors may advance or hold. `linear` is the default easing.
`ease_in_out` smooths the rate across anchors. `optical_flow` is the default
interpolation and estimates in-between motion from adjacent source frames.
`nearest` selects the closest source frame.

## Render limits

The worker checks numeric types and bounds before fetching media. Send integer
fields as JSON integers, such as `"total_frames": 30`. A decimal such as `"total_frames": 30.0`
returns HTTP 400. Omit optional numeric fields when unused.

- Ken Burns requires even dimensions. Width × height × frame count must be at
  most 3840 × 2160 × 900. The frame count is duration × fps, rounded to an integer.
- A grid canvas, including gaps and blank tiles, may contain at most
  4096 × 2160 pixels. Backgrounds accept FFmpeg color names or RGB/RGBA hex
  values, with optional `@alpha` as a decimal from 0 to 1 or a hex byte from
  `0x00` to `0xff`.
- Audio mix delays are limited to 30 minutes per track. Audio arrange output
  is limited to 30 minutes, and segment starts must remain below that limit
  when rounded to milliseconds.
- Animated WebP preserves the display aspect ratio within 4096 pixels per side
  and 4096 × 2160 pixels per frame. Each artifact is limited to 128 MiB.
- Masked compositing and retiming support up to 360 output frames at 1–60 fps,
  source anchors through frame 599, and up to four layers per composite. Use a
  square-pixel SDR canvas with even dimensions, at most 1920 pixels per side
  and 1920 × 1080 pixels total. Apply any rotation to the input beforehand.
  Downloads are limited to 64 MiB each and 120 MiB total. The output limit is
  128 MiB or the worker's lower configured limit.
