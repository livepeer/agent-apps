# Livepeer agent apps

Livepeer apps for Fal inference, FFmpeg media tools, and Daydream Music.

- [Fal runner](fal-app/README.md) registers Fal models and serves inference results over persistent Livepeer sessions.
- [FFmpeg worker](tool-ffmpeg/README.md) runs media tools and uses the [Python tool SDK](tool-ffmpeg/tool-sdk/README.md).
- [Tool adapter](tool-app/README.md) registers FFmpeg capabilities with a Livepeer Node and serves the worker's artifacts to clients.
- [Daydream Music](runtime-app/README.md#activate-daydream-music) generates instrumental music through the managed runtime.

The Fal runner and tool adapter use the [Livepeer Python Gateway SDK](https://github.com/livepeer/livepeer-python-gateway).

For Control Center, download the Fal, FFmpeg, and Daydream definitions from the
matching GitHub release. See the [runtime guide](runtime-app/README.md) for catalog
selection, image references, package access, and custom builds.

## Examples

- [FFmpeg trim example](examples/ffmpeg/README.md) saves a clip from a video URL as an MP4.
- [Fal image generation example](examples/fal/README.md) generates an image from a prompt and prints JSON containing its URL.
- [Daydream examples](examples/daydream/README.md) generate a song through either Daydream offering and print its MP3 URL.
