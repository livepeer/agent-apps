# Managed runtime for Fal and FFmpeg

`agent-fal` and `agent-tools` use one image. The definitions select `BACKEND_KIND=fal`
or `tools` and declare the capabilities, routes, capacities, and prices. The
app reconciler handles registration with Livepeer Node. The Fal definition
supplies `FAL_KEY` from the `lp-app-fal` app secret with key `credential`.

## Use an image and definitions from GitHub

Open the repository's **Releases** page and select `main-<commit>` for the
commit you want. Use `fal.toml` and `tools.toml` for the full catalogs, or
`fal-smoke.toml` and `tools-smoke.toml` for two capabilities per app. Each
app's full and smoke definitions are alternate revisions of the same app.
The release notes say whether each file supports off-chain payments only or
both off-chain and on-chain payments. In Control Center, open **Administration
→ App catalog**, paste each chosen TOML, validate it, and publish it.

The release notes list immutable `linux/amd64` image references for the shared
runtime, standalone Fal runner, tool adapter, and FFmpeg worker. The images also
appear under **Packages** with `sha-<full-commit>` tags.

For the first publish, a package admin must make the `-runtime` package public
in its settings so Control Center can pull it anonymously. New packages are
private by default, and making one public is permanent. Rerun the failed release
job after changing visibility. Keep the three standalone packages private and
grant read access to users who need them. For existing packages, grant this
repository Actions access before publishing. Retain release image digests for
rollbacks.

If GitHub denies release tag creation, push the exact tag at the commit SHA
printed by the workflow using an authorized credential, then rerun the release job.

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
  --images "$work/images.json" --output "$work/definitions" --all
```

This writes `fal.toml` and `tools.toml` for the Control Center app catalog. Omit `--all`
for a smoke subset. With the default FFmpeg catalog, the release assets `tools.toml`
and `tools-smoke.toml` support both off-chain and on-chain payments. Every included
capability needs a positive fixed price for on-chain payments.

## Sessions and artifacts

The managed deployment supplies the app routes and execution capacity. The image
initializes a local job when Node forwards the first request for a reserved
session. Restrict ingress to Node and readiness probes. The managed image uses
Node's route and session ID headers to select the job.

Clients submit and use `/heartbeat`, `/status`, and `/result`. Only the heartbeat
renews the app lease. Clients should release the Node reservation when done.
The app cleans up on lease expiry or shutdown, with best-effort provider cancellation.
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
  cp runtime-app/test_*.py runtime-app/generate.py "$checks" &&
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
