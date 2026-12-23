# Managed runtime for Fal, FFmpeg, and Daydream Music

The Fal, FFmpeg, and Daydream apps use one image. Their definitions
declare capabilities, routes, capacities, and prices. The app reconciler handles
registration with Livepeer Node. The Fal definition
supplies `FAL_KEY` from the `lp-app-fal` app secret with key `credential`.

## Use an image and definitions from GitHub

Open the repository's **Releases** page and select `main-<commit>` for the
commit you want. Choose `fal.toml`, `tools.toml`, `daydream.toml`, or
`daydream-livepeer.toml`. Each definition links its own OpenAPI spec on the same release.
The specs describe endpoints under the `app_url` returned when Node reserves a session.
In a Control Center build with [OpenAPI URL support](https://github.com/livepeer/control-center/pull/157),
open **Administration → App catalog**, paste each chosen TOML, validate it, and
publish it.

Before republishing the expanded Fal catalog, deploy Control Center and Runtime
builds that include [Control Center #177](https://github.com/livepeer/control-center/pull/177).
The catalog exceeds the 128 KiB limit for the app-list environment entry used by
older builds.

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

On the target orchestrator's **Secrets** screen, save the Daydream Songs API key
under `credential` in the `lp-app-daydream` group. Publish either or both
definitions in Control Center and assign them to a runtime enrolled with the
Secrets service. Each offering costs $0.1050 per reservation for one version
and starts with one concurrent session per instance. The definitions share
the same Daydream account, which allows three songs queued or rendering.
[Daydream credit costs and limits](https://gen.daydream.live/docs#cue-limits)

| Offering | Definition | Session workflow |
| --- | --- | --- |
| `daydream/music` | `daydream.toml` | POST `/v1/songs`, then poll `/v1/songs/{id}` every two seconds. Successful polls renew the lease. |
| `daydream/livepeer` | `daydream-livepeer.toml` | POST `/generate` and send `/heartbeat` until you collect `/result`. Read previews and progress from `/status` or `/events`. |

Both offerings support prompts, pictures, reference audio, chord charts, and
cue sheets. Supply pictures and reference audio by HTTPS URL or as an object
with `download_url`. Reference audio also accepts an upload key. The Livepeer
flow accepts `image_url` as shorthand for a picture. A cue sheet needs
`cue.caption` and a `duration` from 2 to 120 seconds or a guide video in
`video.url` or `video.key`. Use `cue.accents` for up to 60 placements of 12
distinct sounds, such as `{"at": 3.5, "sound": "glass chimes"}`.

Both offerings provide the same available MP3, WAV, stems, individual sound,
and scored video links. The Livepeer flow returns the primary MP3 as `url` and
puts takes and cue data under `metadata.daydream`; `/status` exposes available
takes while collection waits for stems.

The lease defaults to 60 seconds (`LR_DAYDREAM_LEASE_S`). The Livepeer flow
waits up to 600 seconds (`DAYDREAM_TIMEOUT_S`) for results and stems. Release
the Node reservation when finished. Daydream can complete and charge for a song
after the reservation ends. Replaying a submission within an active reservation
does not send another POST to Daydream; a new reservation or a retry after the
expired session leaves runtime history can create another billable song. After a
timeout or unusable upstream response, the app returns JSON with HTTP 503. Do
not automatically resubmit after a failure. Terminal native POST replays do not
include `Retry-After`.

### Plan, upload, and edit

Both offerings expose these routes under the reservation's `app_url`.

| Route | Workflow |
| --- | --- |
| `POST /v1/plan` | Send song-shaping fields such as `prompt`, `picture`, or `reference`. To render the preview, submit its `plan_id` with an optional `seed` and `variations: 1` in the same reservation. |
| `POST /v1/uploads` | Send `type` (the MIME type) and `bytes` (the file size). PUT the file to `upload_url` with the same content type before `expires_in` elapses. Send the returned `audio` object as `reference` or edit audio, or use the `video` object as a cue sheet's guide video. |
| `POST /v1/songs/{id}/{n}/edit` | Reserve a new session and send the finished source song's `edit_token` with your edit fields, for example `keep: ["drums", "bass"]`. Poll the new song by ID on `daydream/music`, or collect it through `/result` on `daydream/livepeer`. |

Keep the lease alive with `POST /heartbeat` during longer uploads. Each
reservation permits four plan requests and ten upload requests before its
single render. Plan IDs and upload keys work only in the issuing reservation.

The finished song's `edit_token` is at the top level on `daydream/music` and
under `metadata.daydream` on `daydream/livepeer`. This bearer token authorizes
edits for 24 hours and works across offerings that share the same Daydream
credential and upstream URL.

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

## Managed backend paths

Managed backend paths use public app names with slashes replaced by hyphens,
as in `/apps/storyboard-fal-gemini-text`. Reserve using the discovery URL and
append operation suffixes to the returned `app_url`. The image build sorts
active offerings by name within each backend and rejects duplicate names or
paths. The TOML generator uses the routes in the image context. Control Center
assigns new instance IDs to a replacement revision, so TOML positions can
change without affecting existing instances.

## Sessions and artifacts

The image owns the app routes and local capacity. Use the TOML generated from the
same image build. `paused-fal-base-models.json` omits the listed models' base
apps and legacy variants from generated definitions. Their cost-checked variants
can still run. To stop offering a Fal model, remove its apps from `fal.toml`
and its name from `LR_FAL_MODELS` under `[container.environment]`. Shared
`storyboard/falpay-*` apps run only the listed models. Keep
`FAL_PRICE_GUARD = "refuse"` in the same section. For models with a priced
size rule, both base apps and variants refuse jobs whose estimated Fal cost
exceeds the registration price before dispatch. The guard skips models with no
size block or a size exception. Keep models whose costs cannot be established
paused. Restrict pod ingress to Node and readiness probes. At job admission,
the app scopes the client's `App-Job-Id` to its backend path and runner route.
Later requests must match both. Node forwards the key independently of its
session bindings.
See the [app job contract and migration settings](../live-runner/README.md).

Fal, FFmpeg, and `daydream/livepeer` clients renew the app lease with `/heartbeat`.
Successful song polls renew the `daydream/music` lease. Clients should release
the Node reservation when done.
The app's idle timer cleans up even when no requests arrive, with best-effort
provider cancellation. Requests for expired jobs return HTTP 410 while their
IDs remain in the recent history, which holds up to 100,000 IDs per instance by
default (`LR_APP_SESSION_HISTORY_LIMIT`). Set `LR_APP_SESSION_COMPLETION=1` under
`[container.environment]` once Node supports it. Check that Node's
`SessionIdleTimeout` is positive and allows time for artifact transfers and
retries.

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
  cp runtime-app/test_*.py runtime-app/prepare.py runtime-app/generate.py runtime-app/openapi_spec.py \
    runtime-app/paused-fal-base-models.json "$checks" &&
    chmod -R a+rX "$checks" &&
  docker run --rm --network=none -e PYTHONPATH=/app -e FAL_PRICE_GUARD=refuse --entrypoint python \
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

Before staging, exercise both Daydream workflows through a local Node with an
upstream double. In staging, reserve `daydream/music` and `daydream/livepeer`
through a real Node and submit the same cue sheet with a timed sound and an
HTTPS guide video to each.
Verify the previews and media links through each offering's normal workflow,
then release each reservation. Use a Daydream upstream double to check that
timeouts and upstream 502 and 504 responses reach clients as JSON 503 through
the deployed Cloudflare tunnel.

Before migrating backend paths, check direct pod consumers and Fal or FFmpeg
templates for numbered paths. Deploy a matched image, TOMLs, and OpenAPI specs
from one release. For restricted definitions, preserve the approved offerings
and the `LR_FAL_MODELS` allowlist.

In private staging, verify discovery, reservation, and a completed job for Fal,
FFmpeg, and both Daydream offerings on the new revision while an old session
continues at its original path. The 1,024-registration limit includes draining
registrations, so use separate runtimes or reduce the Fal staging catalog to
fit both revisions. Keep old pods and their matching definitions until sessions
drain. Restore the previous matched release if discovery, dispatch, or a session
fails.

Canary the standalone and managed deployments independently. Before replacing
containers, drain active sessions and record the previous image digests and
matching configuration. Rehearse restoring those digests and configuration,
then widen each rollout after its own smoke checks pass.
