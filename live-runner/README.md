# Live Runner adapter

The adapter runs in the Fal, FFmpeg, and Daydream apps. For each logical job,
the client generates an `App-Job-Id` with `secrets.token_hex(32)` and sends it
through the reserved `app_url`. Reuse it for submission retries, heartbeat,
status, events, results, artifact downloads, and app stop. Treat it as an app
credential and keep it out of URLs, logs, and external requests.

Node selects the registered private backend path for the offering and forwards
`App-Job-Id` unchanged. The app uses the key to identify one job on that path,
independently of Node session bindings.

The app arms a local idle timer at admission. Heartbeats and Daydream's
documented lease renewals keep it alive. On expiry, the app cancels local work
and cleans up its artifacts even if the client sends no further requests. Node
manages its own reservation timeout separately.

Enable `LR_APP_SESSION_COMPLETION=1` once the Node serving the app supports
`Livepeer-Session-Complete` and allows `now` to shorten a collection window.
Terminal results request Node's idle collection window. Native Daydream waits
for stems before signaling a finished song. `POST <app_url>/job/stop` with the
job ID always cancels local work. When completion signaling is enabled, it also
requests immediate Node release. Use the Node stop URL if signaling is disabled or the app is unreachable.
