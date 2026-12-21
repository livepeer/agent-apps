# Live Runner adapter

The adapter runs in the Fal, FFmpeg, and Daydream apps. Generate an
`App-Job-Id` with `secrets.token_hex(32)` for each logical job. Send it through
the reserved `app_url` and reuse it for submission retries, heartbeat, status,
events, results, artifact downloads, and app stop. Treat it as an app credential
and keep it out of URLs, logs, and external requests.

Node forwards `App-Job-Id` unchanged. The app uses it to identify one backend
job on its original app and runner route. App job identity is independent of
Node session IDs and reservation bindings.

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

During migration, apps accept `Livepeer-Session-Id` when `App-Job-Id` is absent.
After clients have migrated and legacy sessions have drained, add
`Livepeer-Session-Id` to Node's excluded request headers and set
`LR_ACCEPT_LEGACY_SESSION_ID=0`.
