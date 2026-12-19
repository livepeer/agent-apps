"""Session admission, execution and lease management for persistent runners."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

from aiohttp import web

from .artifacts import Artifacts

JOB_HEADER = "App-Job-Id"
LEGACY_SESSION_HEADER = "Livepeer-Session-Id"
ROUTE_HEADER = "Livepeer-Runner-Route"
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
JOB_ID = re.compile(r"[0-9a-f]{64}")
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
    def __init__(self, key, session_id, name, backend, route_id):
        self.key = key
        self.session_id = session_id
        self.name = name
        self.backend = backend
        self.route_id = route_id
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
        self.accept_legacy = os.getenv("LR_ACCEPT_LEGACY_SESSION_ID", "1") == "1"
        self.signal_completion = os.getenv("LR_APP_SESSION_COMPLETION", "0") == "1"
        self.standalone_offering: Callable[[str], str | None] | None = None
        self.initial_state = initial_state
        self.log = logger or logging.getLogger(__name__)
        self.shutdown_timeout_s = shutdown_timeout_s
        self.jobs: dict[str | bytes, Job] = {}
        self.cleanups = set()
        self._deferred = set()
        self._closing = False
        self._slots = asyncio.Semaphore(capacity) if capacity is not None else None
        self.history_limit = history_limit
        # The bounded history prevents late requests from recreating recent jobs.
        self._seen = OrderedDict()

    def reserve(self, key, name, route_id):
        session_id = uuid.uuid4().hex if isinstance(key, bytes) else key
        job = Job(key, session_id, name, self.create_job(session_id, name), route_id)
        self.jobs[key] = job
        self._seen[key] = name, route_id
        if len(self._seen) > self.history_limit:
            self._seen.popitem(last=False)
        self.renew(job)
        return job

    def _expire(self, job, deadline):
        if self.jobs.get(job.key) is job and job.deadline == deadline:
            self.log.warning("session %s (%s): SDK lease expired", job.session_id, job.name)
            self.release_soon(job.key)

    def release_soon(self, key):
        job = self.jobs.pop(key, None)
        if job is None:
            return None
        job.lease.cancel()
        job.state = "released"
        job.notify()
        task = asyncio.create_task(self._cleanup(job))
        self.cleanups.add(task)
        task.add_done_callback(self.cleanups.discard)
        return task

    async def release(self, key):
        task = self.release_soon(key)
        if task is not None:
            await asyncio.shield(task)

    async def _cleanup(self, job):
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

    async def close(self):
        self._closing = True
        for key in list(self.jobs):
            self.release_soon(key)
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

    def offering(self, request, route: ManagedRoute | None):
        if route is not None:
            return route.name
        if self.standalone_offering is not None:
            return self.standalone_offering(request.headers.get(ROUTE_HEADER, ""))
        return None

    def has_job_header(self, request):
        return JOB_HEADER in request.headers or (self.accept_legacy and LEGACY_SESSION_HEADER in request.headers)

    def _job_key(self, request, *, require_key):
        values = request.headers.getall(JOB_HEADER, [])
        if values:
            if len(values) != 1 or not JOB_ID.fullmatch(values[0]):
                raise web.HTTPBadRequest(text=f"invalid {JOB_HEADER}")
            # This digest identifies an app job independently of Node session bindings.
            # Digest bytes and legacy ID strings occupy distinct key spaces.
            return hashlib.sha256(bytes.fromhex(values[0])).digest()
        if self.accept_legacy and not require_key:
            legacy_id = request.headers.get(LEGACY_SESSION_HEADER, "")
            if legacy_id:
                if not SAFE_ID.fullmatch(legacy_id):
                    raise web.HTTPNotFound(text="session not found")
                return legacy_id
        raise web.HTTPBadRequest(text=f"{JOB_HEADER} is required")

    async def lookup(self, request, route: ManagedRoute | None = None, *, admit=True, require_key=False, name=None):
        route_id = request.headers.get(ROUTE_HEADER, "")
        offering = self.offering(request, route)
        if not SAFE_ID.fullmatch(route_id) or offering is None or (name is not None and name != offering):
            raise web.HTTPNotFound(text="session not found")
        key = self._job_key(request, require_key=require_key)
        identity = offering, route_id
        job = self.jobs.get(key)
        if job is None:
            if key in self._seen:
                if self._seen[key] != identity:
                    raise web.HTTPNotFound(text="session not found")
                raise web.HTTPGone(text="application session ended")
            if not admit or self._closing:
                raise web.HTTPNotFound(text="session not found")
            job = self.reserve(key, offering, route_id)
        if (job.name, job.route_id) != identity:
            raise web.HTTPNotFound(text="session not found")
        if job.deadline <= asyncio.get_running_loop().time():
            await self.release(key)
            raise web.HTTPGone(text="SDK lease expired")
        return job

    def renew(self, job):
        loop = asyncio.get_running_loop()
        if job.lease is not None and (job.state == "released" or job.deadline <= loop.time()):
            return
        if job.lease is not None:
            job.lease.cancel()
        job.deadline = loop.time() + self.lease_s
        job.lease = loop.call_at(job.deadline, self._expire, job, job.deadline)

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
