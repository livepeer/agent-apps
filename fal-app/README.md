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

The [per-call USD snapshot](catalogue-prices.json) records the fixed prices in
the bundled catalog as of its snapshot date. Set the prices and capacities
for your deployment before registering the runner.

Run the tests from this directory. They use provider and registration doubles.

```sh
python -m pip install ../live-runner 'fal-client>=1.0.3,<2' pytest pytest-asyncio
python -m pytest -q
```
