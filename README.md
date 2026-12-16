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

## fal prices stay in step with fal

Owner rule: never underpay a host, never overcharge a user. Full guide and setup list: [prices/FAL-PRICE-SYNC.md](prices/FAL-PRICE-SYNC.md). `caps.json` holds every fal capability's cost and
`prices/inputs/fal-input-schemas.json` fal's request schemas.

- **Daily** `.github/workflows/fal-price-sync.yaml` runs `prices/fal_sync.py`: it reads fal's pricing API and OpenAPI
  for every active cap. When fal's price moves from the one last seen (`prices/inputs/fal-pricing.json`), the cap
  moves by fal's own ratio (tiers included, rounded up to the micro-dollar); a changed schema replaces the stored
  one; everything is regenerated. It opens or refreshes **one** PR (label `fal-price-sync`), never merged
  automatically. A fal price rise is labelled `host underpaid: urgent` and also opens an issue (and a Discord post
  when `PRICE_SYNC_DISCORD_WEBHOOK` is set). A cap whose price is deliberately not fal's goes under `hold` in
  `prices/inputs/fal-pricing.json`. Dispatch it with `dry_run` to only see the report.
- **After each publish on `main`** `.github/workflows/agent-apps-lock-bump.yaml` opens a simple-infra PR that moves
  `agent-fleet/agent-apps.lock.json` to the new commit. Merging that PR deploys staging; prod moves only by v2 · 3.

Secrets: `FAL_KEY` (fal key), `FLEET_BOT_TOKEN` (fine-grained token, contents + pull requests + issues on
agent-apps and simple-infra), optional `PRICE_SYNC_DISCORD_WEBHOOK`.
