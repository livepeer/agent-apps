"""HTTP routes shared by the standalone and managed servers."""

import asyncio
import json

from aiohttp import web

from .sessions import Sessions

SESSIONS_KEY = web.AppKey("sessions", Sessions)


async def submit_request(
    request, sessions, *, name=None, route=None, prepare=None, validate=None, before_submit=None,
    invalid_json=None, conflict="session already has different parameters",
):
    job = await sessions.lookup(request, route)
    if name is not None and name != job.name:
        raise web.HTTPNotFound(text="session not found")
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


def add_routes(app, sessions, *, route=None, sse_heartbeat=None, artifacts=False):
    prefix = route.path if route is not None else ""

    async def status(request):
        job = await sessions.lookup(request, route)
        if request.method == "POST":
            sessions.renew(job)
        return web.json_response(job.status())

    async def result(request):
        job = await sessions.lookup(request, route)
        if job.result is None:
            return web.json_response(job.status(), status=202)
        reply = job.result
        if isinstance(reply.body, bytes):
            return web.Response(body=reply.body, status=reply.status, content_type=reply.content_type)
        return web.json_response(reply.body, status=reply.status, content_type=reply.content_type)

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
