"""A fake livepeer/node v1.0.13 orchestrator for the runner tests: the heartbeat, O2R, stop and unregister parts
multi_app_runner.py uses (orchestrator/registry.go Heartbeat, http.go heartbeat/runnerStop/unregister)."""
import json
from types import SimpleNamespace

from livepeer_gateway.errors import LivepeerHTTPError

BOOTSTRAP = "orch-secret"
MAX_APPS_PER_RUNNER = 1024  # registry.go maxAppsPerRunner
MAX_BODY = 1 << 20  # http.go maxControlBody


class FakeNode:
    def __init__(self, ids=None):
        self.preset = dict(ids or {})  # app name -> id to assign instead of a generated one
        self.runners = {}  # runner id -> {"credential", "confirmed", "apps": {id: entry}}
        self.heartbeats, self.stops, self.unregistered = [], [], []
        self.readers = {}  # O2R url -> on_event
        self.opened = []  # (O2R url, start_seq) of each reader opened
        self.tokens = {}  # (app id, session id) -> token
        self.sessions = {}  # app id -> its session ids (registry.go app.Sessions)
        self._n = 0

    def options(self):
        return {"post": self.post, "reader": self.reader}

    def _next(self, prefix):
        self._n += 1
        return f"{prefix}{self._n}"

    def forget(self):
        """Node restarted: every runner and its credential is gone."""
        self.runners.clear()

    async def post(self, url, payload, *, headers, timeout):
        assert len(json.dumps(payload)) <= MAX_BODY
        path = url.split("//", 1)[1].split("/", 1)[1]
        if path == "runners/heartbeat":
            return self._heartbeat(url, payload, headers["Authorization"])
        parts = path.split("/")
        if parts[0] == "runners" and parts[2] == "unregister":
            runner = self.runners.get(parts[1])
            if runner is None or headers["Authorization"] != runner["credential"]:
                raise LivepeerHTTPError(401, url)
            self.unregistered.append(parts[1])
            del self.runners[parts[1]]
            return {"ok": True}
        if parts[0] == "runner" and parts[2:5:2] == ["session", "stop"]:
            if self.tokens.get((parts[1], parts[3])) != headers["Livepeer-Session-Token"]:
                raise LivepeerHTTPError(401, url)
            self.stops.append((parts[1], parts[3]))
            return {"ok": True}
        raise LivepeerHTTPError(404, url)

    def _heartbeat(self, url, payload, auth):
        self.heartbeats.append((auth, payload))
        assert set(payload) <= {"runner_id", "apps"}, "apps cannot be mixed with scalar fields"
        assert len(payload["apps"]) <= MAX_APPS_PER_RUNNER
        rid = payload.get("runner_id", "")
        runner = self.runners.get(rid)
        response = {"heartbeat_interval": "5s", "heartbeat_ttl": "30s"}
        if runner is None:
            if auth != BOOTSTRAP:
                raise LivepeerHTTPError(401, url, '{"error":"invalid runner credential"}')
            rid = rid or self._next("runner-")
            runner = self.runners[rid] = {"credential": self._next("cred-"), "confirmed": False, "apps": {}}
            response["heartbeat_secret"] = runner["credential"]
        else:
            if auth != runner["credential"]:
                raise LivepeerHTTPError(401, url)
            runner["confirmed"] = True
        apps = {}
        for entry in payload["apps"]:
            # registry.go validateApp: capacity 0 is read as 1; outside 1..10000 fails the whole heartbeat.
            entry = {**entry, "capacity": entry.get("capacity") or 1, "status": entry.get("status") or "ready"}
            if not 1 <= entry["capacity"] <= 10000:
                raise LivepeerHTTPError(400, url, '{"error":"app and capacity between 1 and 10000 are required"}')
            app_id = entry.get("id") or self.preset.get(entry["app"]) or self._next("app-")
            assert app_id not in apps, "duplicate app id"
            apps[app_id] = entry
        runner["apps"] = apps
        response.update(runner_id=rid, apps=[{"id": i, "status": e["status"],
                                              "session_ids": sorted(self.sessions.get(i, ()))}
                                             for i, e in apps.items()],
                        o2r={"name": "o2r", "url": f"http://node/ai/trickle/{rid}-o2r"})
        return response

    def listed(self):
        """What discovery shows: the apps of confirmed runners, by app name."""
        return {e["app"]: i for r in self.runners.values() if r["confirmed"] for i, e in r["apps"].items()}

    def entry(self, name):
        """The app's registration as node holds it, by app name."""
        return next(e for r in self.runners.values() for e in r["apps"].values() if e["app"] == name)

    def admits(self, name):
        """registry.go checkCapacity, which runs before any payment: a listed app whose status is "ready" and whose
        own sessions are below its capacity."""
        app_id = self.listed().get(name)
        if app_id is None:
            return False
        entry = self.entry(name)
        return entry["status"] == "ready" and len(self.sessions.get(app_id, ())) < entry["capacity"]

    def prices(self):
        return {e["app"]: e["price_info"]["price"] for r in self.runners.values() for e in r["apps"].values()}

    def reader(self, url, *, start_seq, on_event):
        self.readers[url] = on_event
        self.opened.append((url, start_seq))
        node = self

        class Reader:
            stopped = False  # True: the gateway reader gave up (its callback task is done)

            def callback_task(self):
                return SimpleNamespace(done=lambda: self.stopped)

            async def close(self, wait_callback=True):
                node.readers.pop(url, None)

        self.last_reader = Reader()
        return self.last_reader

    async def emit(self, message):
        for on_event in list(self.readers.values()):
            await on_event(message)

    async def reserve(self, name, sid):
        app_id = self.listed()[name]
        self.sessions.setdefault(app_id, set()).add(sid)
        self.tokens[(app_id, sid)] = token = f"token-{sid}"
        await self.emit({"event": "reserved", "app_id": app_id, "session": sid, "session_token": token})

    async def release(self, name, sid):
        app_id = self.listed()[name]
        self.sessions.get(app_id, set()).discard(sid)
        await self.emit({"event": "released", "app_id": app_id, "session": sid})
