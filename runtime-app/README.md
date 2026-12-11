# Managed runtime for Fal, FFmpeg, and Daydream Music

`agent-fal`, `agent-tools`, and `agent-daydream` use one image. Their definitions
declare capabilities, routes, capacities, and prices. The app reconciler handles
registration with Livepeer Node. The Fal definition
supplies `FAL_KEY` from the `lp-app-fal` app secret with key `credential`.

## Use an image and definitions from GitHub

Open the repository's **Releases** page and select `main-<commit>` for the
commit you want. Use `fal.toml`, `tools.toml`, and `daydream.toml` for the apps
you want to run. Each definition links its OpenAPI spec on the same release.
The specs describe endpoints under the `app_url` returned when Node reserves a session.
In a Control Center build with [OpenAPI URL support](https://github.com/livepeer/control-center/pull/157),
open **Administration → App catalog**, paste each chosen TOML, validate it, and
publish it.

Off-chain nodes ignore app prices for payment. On-chain nodes require a
positive price for every app in the definition.

The release notes list immutable `linux/amd64` image references for the shared
runtime, standalone Fal runner, tool adapter, and FFmpeg worker. The images also
appear under **Packages** with `sha-<full-commit>` tags.

For the first publish, a package admin must make the `-runtime` package public
in its settings so Control Center can pull it anonymously. New packages are
private by default, and making one public is permanent. Rerun the failed release
job after changing visibility. The three standalone packages can be private or
public. Grant read access to users who need private packages. For existing
packages, grant this repository Actions access before publishing. Retain release
image digests for rollbacks.

If GitHub denies release tag creation, push the exact tag at the commit SHA
printed by the workflow using an authorized credential, then rerun the release job.

## Activate Daydream Music

Daydream Music runs only in the managed runtime. Publish `daydream.toml` in
Control Center. On the target orchestrator's **Secrets** screen, save the
Daydream Songs API key under `credential` in the `lp-app-daydream` group, then
assign the app to a runtime enrolled with the Secrets service. The app exposes
`daydream/music` at $0.0525 per reservation and supports three concurrent
sessions per instance. Daydream charges 5 credits per version, or 10 per version
for a cue with sounds. [Daydream credit costs](https://gen.daydream.live/docs#cue-limits)

Reserve the offering, then POST one of these inputs to `/generate` under the
returned `app_url`.

- **Text** — Send `prompt` to describe the music.
- **Picture** — Send `picture` as an HTTPS image URL or an object with
  `download_url`. `image_url` also accepts the URL directly. A prompt is
  optional. Daydream accepts JPEG, PNG, GIF, and WebP up to 5 MB.
- **Cue sheet** — Send `cue.caption` with a `duration` from 2 to 120 seconds
  or a guide video using an HTTPS `video.url` or Daydream upload `video.key`.
  The video supplies the duration. You can send both video and duration to
  Daydream. Add an optional `prompt` and use `cue.accents` to place sounds,
  such as `{"at": 3.5, "sound": "glass chimes"}`.

Keep posting `/heartbeat` until you collect `/result`. Read progress from
`/status` or `/events`. Results contain the primary MP3 and available takes,
WAVs, and stems. Cue-sheet results also list the rendered cue, any individual
sound links, and missing sounds under `metadata.daydream`. For video cues,
the sheet is under `metadata.daydream.video.cue` and a scored video link
appears as `video_url` on the take when available. The release's OpenAPI spec
describes the optional parameters for each input.

The session lease defaults to 60 seconds (`LR_DAYDREAM_LEASE_S`). Song
collection times out after 600 seconds (`DAYDREAM_TIMEOUT_S`) and waits up to
30 seconds for stems after the mix is ready. Lease expiry ends the session and
stops polling. Daydream may still complete and charge for a song it accepted.
After an expired session ID leaves the runtime's history, a forwarded
`/generate` retry can start another billable song.

## Build the image and generate definitions

Run these commands from the repository root with Python 3.12 or newer and Docker.
Set `image` to a tag in the registry you want to use.

```sh
work=$(mktemp -d)
image=registry.example/agent-apps:runtime
python3 runtime-app/prepare.py --output "$work/context"
docker build --platform linux/amd64 -t "$image" "$work/context"
docker push "$image"
```

The build embeds the Fal model catalog and the bundled FFmpeg catalog with fixed
USD prices per call. To use your own tool catalog and pricing, pass
`--tools PATH` to `prepare.py` before building.

Use the resulting immutable image reference in `images.json`. Replace the example
digest below with the digest reported by the push.

```sh
printf '{"apps":"registry.example/agent-apps@sha256:%064d"}\n' 0 > "$work/images.json"
python3 runtime-app/generate.py --context "$work/context" \
  --images "$work/images.json" --output "$work/definitions"
```

This writes one TOML and one OpenAPI spec for each app in the output directory.
The TOML links resolve when the `main-<source commit>` release is published.

## Sessions and artifacts

The image bundles the app routes and local execution capacity. Use the generated
TOML from the same image build so Node registers the matching routes and capacity.
Restrict ingress to Node and readiness probes. When Node forwards the first
request for a reserved session, the image binds the session to the backend path
and the route ID supplied by Node. Later requests must match that binding.

Clients submit and use `/heartbeat`, `/status`, and `/result`. Only the heartbeat
renews the app lease. Clients should release the Node reservation when done.
The app cleans up on lease expiry or shutdown, with best-effort provider cancellation.
Requests for expired sessions return HTTP 410 while their IDs remain in the runtime's
recent history, which holds up to 100,000 IDs per instance by default (`LR_APP_SESSION_HISTORY_LIMIT`).
Node release does not trigger immediate app cleanup.

The tools backend starts a worker process group per job. Results contain
session-relative artifact URLs. Keep heartbeating while the client downloads
the files, then release the session. Tool artifacts are limited to 128 MiB per job.

## Test the image

Run the checks with Python as container PID 1 so the process-group tests can verify
that orphaned FFmpeg children are reaped.

```sh
(
  checks=$(mktemp -d) || exit
  trap 'rm -rf "$checks"' EXIT
  cp runtime-app/test_*.py runtime-app/generate.py runtime-app/openapi_spec.py "$checks" &&
    chmod -R a+rX "$checks" &&
    docker run --rm --network=none --entrypoint python \
      -v "$checks:/checks:ro" \
      "$image" -m unittest discover -s /checks -p 'test_*.py'
)
```

The image tests use provider doubles.

## Rollout

For custom builds, build the images from a clean checkout and validate the
generated TOMLs in Control Center. Run a Fal job and an FFmpeg job through Node
for each deployment mode you plan to use.
For the smoke client at `runtime-app/client.py`, set `NODE_URL` to the Node URL
and `SOURCE_URL` to a test video URL. Verify one reservation per job, result and
artifact collection, and reservation release. Confirm the standalone adapter
cleans up on release and the managed adapter cleans up when its app lease expires.

Canary the standalone and managed deployments independently. Before replacing
containers, drain active sessions and record the previous image digests and
matching configuration. Rehearse restoring those digests and configuration,
then widen each rollout after its own smoke checks pass.
