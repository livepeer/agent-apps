# Daydream music examples

The examples find their offerings through Control Center discovery with a
Livepeer Gateway token.

From the repository root, run either script with `uv`.

```sh
uv run examples/daydream/music.py --token "$LIVEPEER_GATEWAY_TOKEN" 'Gentle piano with soft brushed drums'
uv run examples/daydream/livepeer.py --token "$LIVEPEER_GATEWAY_TOKEN" 'Gentle piano with soft brushed drums'
```

Both scripts request one short song, print its MP3 URL, and release the Node
reservation.

- `music.py` submits to `/v1/songs` and polls by song ID to renew the lease.
  [Discover daydream/music](https://controlcenter-api.livepeer.live/discovery?app=daydream/music)
- `livepeer.py` submits to `/generate`, renews the lease with `/heartbeat`, and
  polls `/result`.
  [Discover daydream/livepeer](https://controlcenter-api.livepeer.live/discovery?app=daydream/livepeer)

To run with Python 3.12 or newer, install the dependencies below and use `python`
in place of `uv run`.

```sh
python -m pip install 'aiohttp>=3.9,<4' \
  'livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway.git@7fce97b9cd0387a05771467d0fbfa86fdd1a1807'
```
