# FFmpeg trim example

Use a Livepeer Node that advertises `ffmpeg-trim` in `/discovery`. See the
[standalone FFmpeg setup](../../tool-app/README.md#public-orchestrator-setup)
or deploy the tools definition from the [runtime guide](../../runtime-app/README.md).

From this directory, run with `uv` and a public HTTPS video URL. This example
uses the [MDN sample video](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/video#try_it).

```sh
uv run app.py --node-url http://127.0.0.1:8935 \
  https://developer.mozilla.org/shared-assets/videos/flower.mp4 \
  --start 0.5 --duration 1 --output trimmed.mp4
```

The app trims the video and downloads the MP4. Pick an output path that does
not already exist. Add `--signer-url` with your remote signer's URL if the
Node requires payment.

Alternatively, with Python 3.12 or newer, install the dependencies and replace
`uv run app.py` with `python app.py` in the command above:

```sh
python -m pip install 'aiohttp>=3.9,<4' 'livepeer-gateway>=1.0.0,<2'
```
