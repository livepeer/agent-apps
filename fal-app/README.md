# Fal runner

This app registers each model in [models.json](models.json) as a fixed-price
persistent Livepeer runner. It uses the Fal API for inference and supports
reservation, submission, heartbeat, result collection, and release.

The runner includes an ordered `outputs` list of `{"url": "…"}` objects for
recognized batches, even if only one asset survives moderation. `url` remains
the primary asset URL. Fully moderated results are refusals.

From the repository root, build with `docker build -f fal-app/Dockerfile -t fal-app .`. Set
`FAL_KEY` to your Fal API key and `ORCH_SECRET` to your Node's runner registration
secret. Supply both through the container environment at runtime.

Run the container on a private network shared with your Node. Adjust the Node
URL and the runner URL for that network.

```sh
docker run --rm --name fal-app --network livepeer-runners \
  --env FAL_KEY --env ORCH_SECRET fal-app \
  --orchestrator=http://node:8935 --runner-url=http://fal-app:8990
```

The image ships the bundled catalog. To supply a different one, mount it
read-only and set `LR_MODELS_FILE` to its path inside the container. The path
may also be passed with `--models`. Startup stops if an explicit catalog is
missing, unreadable, or has invalid model entries.

Registration: the app registers every catalog app through as few runners as the
Node allows, each runner heartbeat carrying many apps (Node v1.0.7 or later), so a
host is not limited by the Node's 256 runners. A runner carries at most 512 apps
by default, which every multi-app Node accepts; set `LR_MAX_APPS_PER_RUNNER=1024`
when the Node is v1.0.12 or later. A Node allows 1,024 apps in all. A runner the
Node refuses (for example "app capacity reached") is retried every 30 s and logged.
On shutdown (SIGTERM included) every runner is unregistered at once. The runners
are recorded in `LR_RUNNER_STATE_FILE` (default `/tmp/livepeer-fal-app-runners.json`,
mode 600), so a restart after a crash unregisters them first instead of being
refused until the Node's heartbeat TTL expires. A Node older than v1.0.7 gets one
runner per app: base apps first, then each model's cheapest size variants, up to
240 apps; the rest are logged as not registered.

Set capacities in `models.json`. Prices and size blocks in `models.json` are generated:
edit the inputs under `../prices/inputs/` and run `prices/build_rates.py` and
`prices/sync_prices.py` (see `prices/` for the cost function the image copies).

`FAL_PRICE_GUARD` decides what an app does with a request whose fal cost is
above the app's own price. `log` (the default) runs it and logs it, as before.
`refuse` answers 413 before anything is sent to fal, on every app (the base app
and each size variant): code `size_above_price` (with `model_id`, `price`,
`cost` and `quantity`), `size_unknown` when the cost cannot be worked out (a
size set by an input file's length is admitted only when the app's price covers
the longest length allowed), or `size_unpriced` for an unrated tier. Models
whose cost cannot be proven (a size `exception`) keep running, logged.

Run the tests from this directory. They use provider and registration doubles.

```sh
python -m pip install ../live-runner 'fal-client>=1.0.3,<2' pytest pytest-asyncio
python -m pytest -q
```
