"""Session admission, execution and lease management for persistent runners."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

from aiohttp import web

from .artifacts import Artifacts

SESSION_HEADER = "Livepeer-Session-Id"
ROUTE_HEADER = "Livepeer-Runner-Route"
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
CLEANUP_TIMEOUT_S = 5.0
DEFAULT_HISTORY_LIMIT = 100_000


@dataclass
class Result:
    status: int
    body: Any
    content_type: str = "application/json"
    artifacts: Artifacts | None = None
    headers: dict[str, str] | None = None


class BackendJob(Protocol):
    async def run(self, payload: Any, report_progress: Callable[[dict], None]) -> Result: ...

    async def cancel(self) -> asyncio.Task[None] | None:
        """Cancel work, returning a task if provider submission is still in flight."""
        ...


@dataclass(frozen=True)
class ManagedRoute:
    name: str
    path: str


class Job:
    def __init__(self, session_id, name, backend, route_id, stop):
        self.session_id = session_id
        self.name = name
        self.backend = backend
        self.route_id = route_id
        self.stop = stop
        self.state = "reserved"
        self.payload_key = None
        self.progress = None
        self.result: Result | None = None
        self.changed = asyncio.Event()
        self.execution = None
        self.cancelling = False
        self.lease = None

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def status(self):
        out = {"session_id": self.session_id, "state": self.state}
        if self.progress is not None:
            out["progress"] = self.progress
        if self.result is not None:
            out.update(result_url="/result", content_type=self.result.content_type)
        return out

    def report_progress(self, progress):
        if self.state != "released":
            self.state = "running"
            self.progress = progress
            self.notify()


async def cancel_quietly(task):
    if task is not None and not task.done():
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


class Sessions:
    def __init__(
        self, lease_s: float, create_job: Callable[[str, str], BackendJob], *,
        reserve_wait_s: float = 5.0, reserve_warn_ms: int = 5000,
        initial_state: str = "running", capacity: int | None = None,
        history_limit: int = DEFAULT_HISTORY_LIMIT, logger=None,
        shutdown_timeout_s: float | None = None,
    ):
        if not 0 < lease_s < float("inf"):
            raise ValueError("session lease must be finite and positive")
        if capacity is not None and capacity < 1:
            raise ValueError("managed capacity must be positive")
        if history_limit < 1:
            raise ValueError("LR_APP_SESSION_HISTORY_LIMIT must be positive")
        self.lease_s = lease_s
        self.create_job = create_job
        self.reserve_wait_s = reserve_wait_s
        self.reserve_warn_ms = reserve_warn_ms
        self.initial_state = initial_state
        self.log = logger or logging.getLogger(__name__)
        self.shutdown_timeout_s = shutdown_timeout_s
        self.jobs: dict[str, Job] = {}
        self.cleanups = set()
        self._deferred = set()
        self._closing = False
        self._changed = asyncio.Event()
        self._slots = asyncio.Semaphore(capacity) if capacity is not None else None
        self.history_limit = history_limit
        # Managed mode records admissions in order, including live sessions.
        # The bounded history prevents late requests from recreating recent jobs.
        self._seen = OrderedDict()

    def reserve(self, sid, name, route_id, stop=None):
        if self._closing or sid in self.jobs:
            return
        job = Job(sid, name, self.create_job(sid, name), route_id, stop)
        self.jobs[sid] = job
        self.renew(job)
        self._changed.set()
        self._changed = asyncio.Event()

    def standalone_callbacks(self, name, registration):
        def reserve(event):
            # A reserve callback can arrive before register_runner returns.
            def runner_id():
                return getattr(registration(), "runner_id", None)

            async def stop(sid):
                await registration().stop_session(sid)

            self.reserve(event.session_id, name, runner_id, stop)

        def release(event):
            self.release_soon(event.session_id)

        return {"on_session_reserve": reserve, "on_session_release": release}

    def _expire(self, job):
        self.log.warning("session %s (%s): SDK lease expired", job.session_id, job.name)
        self.release_soon(job.session_id, stop=True)

    def release_soon(self, sid, *, stop=False):
        job = self.jobs.pop(sid, None)
        if job is None:
            return None
        job.lease.cancel()
        job.state = "released"
        job.notify()
        # Keep the event reader moving while provider or subprocess cleanup runs.
        task = asyncio.create_task(self._cleanup(job, stop))
        self.cleanups.add(task)
        task.add_done_callback(self.cleanups.discard)
        return task

    async def release(self, sid, *, stop=False):
        task = self.release_soon(sid, stop=stop)
        if task is not None:
            await asyncio.shield(task)

    async def _cleanup(self, job, stop):
        if job.execution is not None:
            # Once teardown starts, let it finish without a second cancellation.
            if job.result is None and not job.cancelling:
                job.execution.cancel()
            with suppress(asyncio.CancelledError):
                await job.execution
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
        if not job.cancelling:
            await self._cancel(job)
        if stop and job.stop is not None:
            try:
                await asyncio.wait_for(job.stop(job.session_id), CLEANUP_TIMEOUT_S)
            except Exception:
                self.log.warning("Runner stop failed for session %s", job.session_id, exc_info=True)

    async def close(self):
        self._closing = True
        self._changed.set()
        for sid in list(self.jobs):
            self.release_soon(sid, stop=True)
        loop = asyncio.get_running_loop()
        deadline = None if self.shutdown_timeout_s is None else loop.time() + self.shutdown_timeout_s
        # Ordinary cleanup can put a late provider handle in the deferred set.
        for tasks in (self.cleanups, self._deferred):
            if not tasks:
                continue
            if deadline is None:
                await asyncio.gather(*tasks)
                continue
            done, pending = await asyncio.wait(tasks, timeout=deadline - loop.time())
            for task in done:
                if not task.cancelled() and (error := task.exception()) is not None:
                    self.log.error("Session cleanup failed during shutdown", exc_info=error)
            if pending:
                self.log.warning("Timed out draining session cleanup on shutdown")
                for task in pending | self._deferred:
                    task.cancel()
                return

    async def _wait_for_reserve(self, sid):
        if sid in self.jobs:
            return
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            async with asyncio.timeout(self.reserve_wait_s):
                while sid not in self.jobs and not self._closing:
                    await self._changed.wait()
        except TimeoutError:
            self.log.warning("session=%s reserve_wait_ms=%d reserve event not found within %.1fs",
                             sid, round((loop.time() - started) * 1000), self.reserve_wait_s)
            raise web.HTTPNotFound(text="session not found") from None
        if sid not in self.jobs:
            raise web.HTTPNotFound(text="session not found")
        wait_ms = round((loop.time() - started) * 1000)
        self.log.log(logging.WARNING if wait_ms > self.reserve_warn_ms else logging.INFO,
                     "session=%s reserve_wait_ms=%d reserve event arrived after the first app request",
                     sid, wait_ms)

    async def lookup(self, request, route: ManagedRoute | None = None, *, admit=True):
        sid = request.headers.get(SESSION_HEADER, "")
        route_id = request.headers.get(ROUTE_HEADER)
        if route is None:
            if not sid:
                raise web.HTTPBadRequest(text=f"{SESSION_HEADER} is required")
            await self._wait_for_reserve(sid)
        else:
            if not SAFE_ID.fullmatch(route_id or "") or not SAFE_ID.fullmatch(sid):
                raise web.HTTPNotFound()
            if sid not in self.jobs and not self._closing:
                identity = route.name, route_id
                if sid in self._seen:
                    if self._seen[sid] != identity:
                        raise web.HTTPNotFound()
                    raise web.HTTPGone(text="application session ended")
                if not admit:
                    raise web.HTTPNotFound(text="session not found")
                # Node authorizes the request and supplies the reservation's opaque route ID.
                self.reserve(sid, route.name, lambda: route_id)
                self._seen[sid] = identity
                if len(self._seen) > self.history_limit:
                    self._seen.popitem(last=False)

        job = self.jobs.get(sid)
        if job is None or route_id is None or route_id != job.route_id() or (route and route.name != job.name):
            raise web.HTTPNotFound(text="session not found")
        if job.deadline <= asyncio.get_running_loop().time():
            await self.release(sid, stop=True)
            raise web.HTTPGone(text="SDK lease expired")
        return job

    def renew(self, job):
        if job.lease is not None:
            job.lease.cancel()
        loop = asyncio.get_running_loop()
        job.deadline = loop.time() + self.lease_s
        job.lease = loop.call_at(job.deadline, self._expire, job)

    def submit(self, job, payload, *, prepare=None, validate=None, conflict="session already has different parameters"):
        if job.state == "released" or job.deadline <= asyncio.get_running_loop().time():
            raise web.HTTPGone(text="session ended while reading parameters")
        if validate is not None:
            validate(job.backend, payload)
        key = json.dumps(payload, sort_keys=True)
        if job.payload_key is not None:
            if key != job.payload_key:
                raise web.HTTPConflict(text=conflict)
            return
        run_payload = prepare(job.backend, payload) if prepare is not None else payload
        job.payload_key = key
        job.state = self.initial_state
        job.notify()
        job.execution = asyncio.create_task(self._execute(job, run_payload))

    async def _execute(self, job, payload):
        rejection = payload if isinstance(payload, Result) else None
        slots = self._slots if rejection is None else None
        succeeded = False
        if slots is not None:
            await slots.acquire()
        try:
            if job.state == "released" or job.deadline <= asyncio.get_running_loop().time():
                return
            try:
                result = rejection if rejection is not None else await job.backend.run(payload, job.report_progress)
            except Exception:
                self.log.exception("session %s (%s) failed", job.session_id, job.name)
                result = Result(500, {"error": "job execution failed"})
            if job.state == "released":
                return
            job.result = result
            succeeded = 200 <= result.status < 300
            job.state = "completed" if succeeded else "failed"
            job.notify()
        finally:
            if not succeeded:
                await self._cancel(job, slots)
            elif slots is not None:
                slots.release()

    async def _cancel(self, job, slots=None):
        job.cancelling = True
        try:
            pending = await job.backend.cancel()
        except Exception:
            self.log.exception("cleanup failed for session %s", job.session_id)
            pending = None
        if pending is None:
            if slots is not None:
                slots.release()
            return

        # A late provider handle occupies capacity until cancellation finishes.
        def done(task):
            self._deferred.discard(task)
            if slots is not None:
                slots.release()

        self._deferred.add(pending)
        pending.add_done_callback(done)
