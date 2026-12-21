"""HTTP routes shared by the standalone and managed servers."""

import asyncio
import json

from aiohttp import web

from .sessions import JOB_HEADER, LEGACY_SESSION_HEADER, Sessions

SESSIONS_KEY = web.AppKey("sessions", Sessions)
COMPLETE_HEADER = "Livepeer-Session-Complete"


async def submit_request(
    request, sessions, *, name=None, route=None, prepare=None, validate=None, before_submit=None,
    invalid_json=None, conflict="session already has different parameters",
):
    job = await sessions.lookup(request, route, name=name)
    try:
        payload = await request.json()
    except Exception as exc:
        if invalid_json is not None:
            return web.json_response({"error": invalid_json}, status=400)
        if isinstance(exc, (ValueError, TypeError)):
            raise web.HTTPBadRequest(text="parameters must be a JSON object") from None
        raise
    if before_submit is not None:
        await before_submit(job, payload)
    sessions.submit(job, payload, prepare=prepare, validate=validate, conflict=conflict)
    return web.json_response(job.status(), status=202)


def completion_headers(sessions, job, response_status):
    if (sessions.signal_completion and isinstance(job.key, bytes)
            and (response_status in (200, 204) or 400 <= response_status < 600)):
        return {COMPLETE_HEADER: "idle"}
    return {}


async def protect_job_response(request, response):
    if JOB_HEADER in request.headers or LEGACY_SESSION_HEADER in request.headers:
        response.headers["Cache-Control"] = "no-store"


def add_stop_route(app, sessions, route=None):
    async def stop(request):
        job = await sessions.lookup(request, route, admit=False, require_key=True)
        sessions.release_soon(job.key)
        headers = {COMPLETE_HEADER: "now"} if sessions.signal_completion else None
        return web.Response(status=204, headers=headers)

    prefix = route.path if route is not None else ""
    app.router.add_post(prefix + "/job/stop", stop)
    if protect_job_response not in app.on_response_prepare:
        app.on_response_prepare.append(protect_job_response)


def add_routes(app, sessions, *, route=None, sse_heartbeat=None, artifacts=False):
    prefix = route.path if route is not None else ""
    add_stop_route(app, sessions, route)

    async def status(request):
        job = await sessions.lookup(request, route)
        if request.method == "POST":
            sessions.renew(job)
        return web.json_response(job.status())

    async def result(request):
        keyed = JOB_HEADER in request.headers
        job = await sessions.lookup(request, route, admit=not keyed)
        if keyed and job.execution is None:
            raise web.HTTPNotFound(text="job not submitted")
        if job.result is None:
            return web.json_response(job.status(), status=202)
        reply = job.result
        headers = completion_headers(sessions, job, reply.status) if request.method == "GET" else {}
        if isinstance(reply.body, bytes):
            return web.Response(body=reply.body, status=reply.status, content_type=reply.content_type, headers=headers)
        return web.json_response(reply.body, status=reply.status, content_type=reply.content_type, headers=headers)

    async def events(request):
        job = await sessions.lookup(request, route)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(request)
        try:
            while True:
                changed = job.changed
                event = ("released" if job.state == "released" else "progress" if job.result is None
                         else "result-ready" if job.result.status == 200 else "error")
                await response.write(f"event: {event}\ndata: {json.dumps(job.status())}\n\n".encode())
                if job.state == "released" or job.result is not None:
                    break
                try:
                    await asyncio.wait_for(changed.wait(), sse_heartbeat())
                except TimeoutError:
                    await response.write(b"event: heartbeat\ndata: {}\n\n")
        except ConnectionResetError:
            pass
        return response

    async def artifact(request):
        job = await sessions.lookup(request, route)
        if job.result is None or job.result.status != 200 or job.result.artifacts is None:
            raise web.HTTPNotFound(text="artifact not found")
        return await job.result.artifacts.stream(request, request.match_info["id"])

    app.router.add_post(prefix + "/heartbeat", status)
    app.router.add_get(prefix + "/status", status)
    app.router.add_get(prefix + "/result", result)
    if sse_heartbeat is not None:
        app.router.add_get(prefix + "/events", events)
    if artifacts:
        path = "/artifacts/{id:[a-f0-9]{32}}" if route else "/artifacts/{id}"
        app.router.add_get(prefix + path, artifact)
