# livepeer-tool-adapter — the tool-app

Runs tool capabilities as fixed-price persistent Live Runner sessions. The adapter
calls the tool container over HTTP, retains its output on the shared volume, and
returns an artifact manifest. The client downloads artifacts during the session.

## Session contract

After reserving through Node, the client sends its `App-Job-Id` on every app
request. Node supplies `Livepeer-Runner-Route`. `POST /<capability>` (also
`POST /inference/<capability>`) accepts one JSON request and answers 202 immediately.
An identical repeat returns its state; a different body returns 409. Calls without
a session return 400 before executing the tool.

`GET /result` returns 202 while running, then the tool's error status or:

```json
{"data":{"artifacts":[{"url":"/artifacts/0123456789abcdef0123456789abcdef","filename":"out.mp4","content_type":"video/mp4","size_bytes":2048}],"capability":"ffmpeg-trim","kind":"tool","metadata":{"format":"mp4"},"elapsed_ms":123,"units_metered":1,"unit_kind":"call"}}
```

Only successful standalone results with a positive configured USD price include
`data.configured_fixed_price_usd`. It gives the price per reservation from the tool
configuration used at submission. An admin reload or replacement can leave the
active registration with a different price. Use a trusted payment record to
reconcile charges.

Fetch each artifact with `GET <reserved-app-url>/artifacts/<id>`. The adapter checks
the session and runner, then serves the registered regular file inside the job
directory. Current tools emit one artifact. Tools that publish results return
`data.url`. The SDK uploader also accepts an allowlisted `output_prefix`.

`POST /heartbeat` renews the SDK lease; `GET /status` and `GET /result` do not.
The SDK must keep renewing until downloads and uploads finish, then stop the
session. The local app timer removes files on lease expiry even when requests
stop arriving. App stop, failure, and shutdown also clean up files. Restart
loses in-memory jobs and removes abandoned `.tool-jobs` directories. The input
fetch cache survives a restart. See the
[app job contract and migration settings](../live-runner/README.md).

## Public-orchestrator setup

Build with `docker build -f tool-app/Dockerfile -t tool-app .` and
`docker build -t tool-ffmpeg tool-ffmpeg` from the repository root.
Join both containers to a private Docker network reachable by your Livepeer Node.
Name the FFmpeg container `tool-ffmpeg` and mount a dedicated named volume at
`/shared` in both containers. Run the worker without Linux capabilities and with
CPU, memory, and process limits appropriate for the host.

For a local checkout, run `python -m pip install ./live-runner ./tool-app` and install
the gateway dependency pinned in the [Dockerfile](Dockerfile) for Node registration.

Configure the adapter with:

| Variable | Value |
|---|---|
| `ORCH_URL` | Node's runner-facing URL |
| `ORCH_SECRET` | Node's runner registration secret |
| `ADAPTER_URL` | adapter address reachable by Node, e.g. `http://tool-app:9090` |
| `CAPABILITIES_JSON` | Contents of [capabilities.example.json](capabilities.example.json) for an off-chain Node, or operator-supplied tool rows |
| `BACKEND_TIMEOUT` | backend call timeout in seconds. Defaults to 1210 for HTTP tools and 300 for MCP |
| `LR_TOOL_LEASE_S` | lease seconds, default 60; longer than the SDK heartbeat interval |
| `SHARED_VOLUME` | `/shared` by default |

Expose the Node API to clients. Keep the adapter and ffmpeg ports private to Node
and their container network: they trust session headers supplied by Node. The
calling client fetches artifacts over the active session. If it republishes them
to object storage, the storage credentials belong on the client side.

`GET /health`, `GET /capabilities`, and the `ADMIN_BEARER`-gated `/admin/*` surface
remain available.
