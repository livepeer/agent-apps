"""One Live Runner that carries every fal app in one `apps[]` heartbeat (LPA-819).

livepeer/node v1.0.13 holds at most 256 runners per orchestrator but 1,024 apps per runner and per orchestrator, so
a fal host with ~960 apps registers them as ONE runner instead of one runner per app. Requires node >= v1.0.13.

Node protocol (orchestrator/registry.go, http.go at v1.0.13):
- The first heartbeat, with the bootstrap secret, creates the runner and returns its runner_id, heartbeat_secret,
  the app ids and the runner's O2R channel. Apps are listed only after a second, confirming heartbeat, so that one
  is sent at once. Later heartbeats use the heartbeat_secret.
- An entry without an id gets a new id on every heartbeat (and the old app drains), so node's ids are sent back.
- 401 means node forgot the runner (restart or TTL expiry): register again with the same ids.
- Each O2R event carries app_id; a session stop goes to /runner/{app_id}/session/{session_id}/stop.
- Each heartbeat replaces an existing app's fields in place (registry.go:537), capacity and status included, without
  a new registration. Node admits a reservation only while the app's status is "ready" and its own sessions are below
  its capacity (registry.go:655, 691, 730), before any payment (payment.go:25, 93, 124). Capacity 0 is read as 1 and
  anything outside 1..10000 fails the whole heartbeat (registry.go:365-374); an app left out of a heartbeat drains and
  is removed (registry.go:541-547). So `live` turns admission off with a status other than "ready", never with
  capacity 0 or by leaving an app out.

Only public livepeer_gateway names are used (test_multi_app_runner.py imports each one).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from contextlib import suppress
from typing import Any
from urllib.parse import quote

from livepeer_gateway.channel_reader import ChannelReader
from livepeer_gateway.errors import LivepeerHTTPError
from livepeer_gateway.http import post_json
from livepeer_gateway.live_runner import LiveRunnerSessionEvent

log = logging.getLogger("fal-app")

# Retry delay before the runner is registered: node drops a runner 30 s after its last heartbeat (--heartbeat-ttl).
RETRY_DELAY_S = 30.0
DEFAULT_INTERVAL_S = 5.0
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
_DURATION_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}


def go_duration_s(value: Any, default: float) -> float:
    """Seconds in a Go time.Duration string such as "5s" or "1m30s"; `default` for anything else."""
    parts = _DURATION_PART.findall(value) if isinstance(value, str) else []
    if not parts or "".join(n + u for n, u in parts) != value.strip():
        return default
    return sum(float(n) * _DURATION_UNITS[u] for n, u in parts)


class AppHandle:
    """The registration route and optional session controls for one app."""

    def __init__(self, runner: MultiAppRunner, name: str):
        self._runner, self._name = runner, name

    @property
    def runner_id(self) -> str | None:
        # Node routes a session to the runner with Livepeer-Runner-Route = the app's id.
        return self._runner.ids.get(self._name)

    async def stop_session(self, session_id: str) -> None:
        await self._runner.stop_session(self._name, session_id)


class MultiAppRunner:
    def __init__(self, orchestrator: str, secret: str, *, timeout: float = 5.0, post=post_json, reader=ChannelReader):
        self.orchestrator = orchestrator.rstrip("/")
        self.apps: dict[str, dict] = {}  # app name -> heartbeat entry without its id
        self.callbacks: dict[str, dict] = {}  # app name -> on_session_reserve / on_session_release
        self.ids: dict[str, str] = {}  # app name -> node's app id
        self.sessions: dict[str, int] = {}  # app name -> node's sessions on it, from the last heartbeat response
        # app name -> the fields (status, capacity) that replace the app's static ones on each heartbeat; {} keeps them
        self.live = None
        self.runner_id = ""
        self.interval = DEFAULT_INTERVAL_S
        self._names: dict[str, str] = {}
        self._tokens: dict[str, str] = {}  # session id -> session token (never logged)
        self._bootstrap, self._credential = secret, None
        self._timeout, self._post_json, self._reader_factory = timeout, post, reader
        self._reader, self._o2r_url, self._task = None, None, None

    def add(self, name: str, entry: dict, callbacks: dict | None = None) -> None:
        self.apps[name], self.callbacks[name] = {**entry, "app": name}, callbacks or {}

    def offering(self, route_id: str) -> str | None:
        return self._names.get(route_id)

    def handle(self, name: str) -> AppHandle:
        return AppHandle(self, name)

    async def start(self) -> None:
        try:
            await self.heartbeat()
            log.info("registered runner_id=%s with %d apps", self.runner_id, len(self.apps))
        except Exception as exc:  # noqa: BLE001 - the loop retries
            log.warning("runner registration failed; retrying every %ss: %s", RETRY_DELAY_S, exc)
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval if self._credential else RETRY_DELAY_S)
            try:
                await self.heartbeat()
            except Exception as exc:  # noqa: BLE001 - next interval
                log.warning("runner heartbeat failed (%d apps): %s", len(self.apps), exc)

    async def heartbeat(self) -> None:
        if self._credential:
            try:
                return await self._apply(await self._post("/runners/heartbeat", self._payload(), self._credential))
            except LivepeerHTTPError as exc:
                if exc.status_code != 401:
                    raise
                log.warning("node no longer knows runner %s; registering again", self.runner_id)
                self._credential = None
        await self._apply(await self._post("/runners/heartbeat", self._payload(), self._bootstrap))
        if not self._credential:
            raise RuntimeError("node registered the runner without a heartbeat_secret")
        # Node lists a new runner's apps only after it confirms them with its own credential.
        await self._apply(await self._post("/runners/heartbeat", self._payload(), self._credential))

    def _entry(self, name: str, entry: dict) -> dict:
        if self.live is not None:
            try:
                entry = {**entry, **self.live(name)}
            except Exception:  # noqa: BLE001 - a broken estimate must not stop the heartbeat that keeps every app
                log.exception("live admission failed for %s; sending its static entry", name)
        return {**entry, "id": self.ids[name]} if name in self.ids else entry

    def _payload(self) -> dict:
        apps = [self._entry(name, entry) for name, entry in self.apps.items()]
        return {"runner_id": self.runner_id, "apps": apps} if self.runner_id else {"apps": apps}

    async def _post(self, path: str, payload: dict, auth: str, header: str = "Authorization") -> dict:
        return await self._post_json(self.orchestrator + path, payload, headers={header: auth}, timeout=self._timeout)

    async def _apply(self, data: dict) -> None:
        if not isinstance(data.get("runner_id"), str) or not data["runner_id"]:
            raise RuntimeError("heartbeat response has no runner_id")
        self.runner_id = data["runner_id"]
        if isinstance(data.get("orchestrator"), str) and data["orchestrator"].strip():
            self.orchestrator = data["orchestrator"].strip().rstrip("/")
        self.interval = go_duration_s(data.get("heartbeat_interval"), DEFAULT_INTERVAL_S)
        if isinstance(data.get("heartbeat_secret"), str) and data["heartbeat_secret"]:
            self._credential = data["heartbeat_secret"]
        # Node answers the entries in the order they were sent (then any draining ones).
        for name, app in zip(self.apps, data.get("apps") or []):
            self.ids[name] = app["id"]
            self.sessions[name] = len(app.get("session_ids") or [])
        self._names = {app_id: name for name, app_id in self.ids.items()}
        url = (data.get("o2r") or {}).get("url")
        if url and any(self.callbacks.values()) and (url != self._o2r_url or not self._reader_running()):
            # The gateway's reader ends for good after a few failed reads (a node blip). Every app's sessions arrive
            # on this one channel, so a reader that stopped on the same channel reads it again from its latest
            # event (-2; replaying a reserve or release is harmless) instead of leaving every app deaf.
            same = url == self._o2r_url
            if same:
                log.warning("O2R reader of runner %s stopped; reading the channel again", self.runner_id)
            await self._close_reader()
            self._o2r_url = url
            self._reader = self._reader_factory(url, start_seq=-2 if same else 0, on_event=self._on_o2r)

    async def _on_o2r(self, message: dict) -> None:
        event, sid, name = message.get("event"), message.get("session"), self._names.get(message.get("app_id"))
        if event not in ("reserved", "released") or not isinstance(sid, str) or not sid or name is None:
            if message.get("keep") != "alive":
                log.debug("O2R event %s for app %s ignored", event, message.get("app_id"))
            return
        token = message.get("session_token") if event == "reserved" else ""
        if token:
            self._tokens[sid] = token
        elif event == "released":
            self._tokens.pop(sid, None)
        callback = self.callbacks[name].get("on_session_reserve" if event == "reserved" else "on_session_release")
        if callback is None:
            return
        try:
            result = callback(LiveRunnerSessionEvent(
                session_id=sid, event=event, timestamp=message.get("timestamp"), raw=message,
                session_token=token or "",
            ))
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("%s callback failed for session %s on %s", event, sid, name)

    async def stop_session(self, name: str, session_id: str) -> None:
        token = self._tokens.get(session_id)
        if not token:
            raise RuntimeError(f"session {session_id!r} has no session token")
        path = f"/runner/{quote(self.ids[name], safe='')}/session/{quote(session_id, safe='')}/stop"
        await self._post(path, {}, token, header="Livepeer-Session-Token")
        self._tokens.pop(session_id, None)

    def _reader_running(self) -> bool:
        task = self._reader.callback_task() if self._reader is not None else None
        return task is not None and not task.done()

    async def _close_reader(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            with suppress(Exception):
                await reader.close(wait_callback=False)

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self._close_reader()
        if self._credential and self.runner_id:
            try:
                await self._post(f"/runners/{quote(self.runner_id, safe='')}/unregister", {}, self._credential)
            except Exception as exc:  # noqa: BLE001 - node expires it after its TTL anyway
                log.warning("runner unregister failed: %s", exc)
