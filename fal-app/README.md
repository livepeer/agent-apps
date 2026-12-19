# Fal runner

This app registers each model in [models.json](models.json) as a fixed-price
persistent Livepeer app, all on one runner (one heartbeat with an `apps[]` entry
per app; [multi_app_runner.py](multi_app_runner.py)), so it needs livepeer/node
v1.0.13 or later. It uses the Fal API for inference and supports reservation,
submission, heartbeat, result collection, and release. See the
[app job contract and migration settings](../live-runner/README.md).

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

Set bundled capacities under `fal.capacity` in [caps.json](../caps.json). Run
`python3 prices/sync_prices.py` from the repository root to rebuild the catalog.
Set `fal.managed_only` to exclude a model from standalone fal apps while keeping it available to Control Center Runtime apps.

`FAL_PRICE_GUARD` decides what an app does with a request whose fal cost is
above the app's own price. `log` (the default) runs it and logs it, as before.
`refuse` answers 413 before anything is sent to fal, on every app (the base app
and each size variant): code `size_above_price` (with `model_id`, `price`,
`cost` and `quantity`), `size_unknown` when the cost cannot be worked out (a
size set by an input file's length is admitted only when the app's price covers
the longest length allowed), or `size_unpriced` for an unrated tier. Models
whose cost cannot be proven (a size `exception`) keep running, logged.

Run the tests from this directory. They use a provider double and a fake node
([fake_node.py](fake_node.py)).

```sh
python -m pip install ../live-runner 'fal-client>=1.0.3,<2' pytest pytest-asyncio \
  'livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway@61061410ce760eee4e680f3447cc6982cae667d7'
python -m pytest -q
```
