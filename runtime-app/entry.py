"""Serve Control Center's assigned app paths using the in-process Live Runner adapter."""

import json
import os
import shutil
import tempfile
from functools import partial
from pathlib import Path

from aiohttp import web

from livepeer_live_runner.routes import SESSIONS_KEY, add_routes
from livepeer_live_runner.sessions import DEFAULT_HISTORY_LIMIT, ManagedRoute, Sessions

HERE = Path(__file__).parent


def _fal_app(app, routes, options):
    import fal_app

    names = {route.name for route in routes}
    # The size variants (LPA-819) are routes only when the operator published fal-sized.toml.
    full = fal_app.with_variants(fal_app._load_models(HERE / "models.json"), HERE / "variants.json")
    catalog = {name: meta for name, meta in full.items() if fal_app.APP_PREFIX + name in names}
    if len(catalog) != len(names):
        raise RuntimeError("Fal catalog does not match Runtime apps")
    sessions = fal_app.fal_sessions(catalog, **options)
    for route in routes:
        fal_app.add_fal_routes(app, sessions, route)
    return sessions


def _tool_app(app, routes, options):
    from livepeer_tool_adapter.config import ToolCapability
    from livepeer_tool_adapter.jobs import ToolJob, submit_tool
    from supervise import execute_process

    names = {route.name for route in routes}
    catalog = json.loads((HERE / "tools.json").read_text())
    caps = {cap["name"]: ToolCapability.from_dict(cap) for cap in catalog
            if cap.get("kind", "tool") == "tool" and cap["name"] in names}
    if caps.keys() != names:
        raise RuntimeError("Tool catalog does not match Runtime apps")

    jobs_dir = Path(tempfile.gettempdir()) / "livepeer-runtime-jobs"
    shutil.rmtree(jobs_dir, ignore_errors=True)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    executor = partial(execute_process, HERE / "worker.py", int(os.environ.get("BACKEND_TIMEOUT", "300")))
    sessions = Sessions(
        float(os.environ.get("LR_TOOL_LEASE_S", "60")),
        lambda sid, name: ToolJob(sid, executor, jobs_dir, managed=True),
        **options,
    )

    def add_tool_routes(route):
        add_routes(app, sessions, route=route, artifacts=True)

        async def submit(request):
            return await submit_tool(request, sessions, caps[route.name], route=route)

        app.router.add_post(f"{route.path}/{route.name}", submit)

    for route in routes:
        add_tool_routes(route)
    return sessions


def create_app():
    specs = json.loads(os.environ["LIVEPEER_RUNTIME_APPS"])
    instance = os.environ["LIVEPEER_RUNTIME_INSTANCE_ID"]
    routes = [ManagedRoute(spec["name"], spec["path"], f"r-{instance}-{n}") for n, spec in enumerate(specs)]
    options = {
        "capacity": int(os.environ["LIVEPEER_RUNTIME_CAPACITY"]),
        "history_limit": int(os.environ.get("LR_APP_SESSION_HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT)),
    }

    async def health(request):
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/health", health, allow_head=False)
    if os.environ["BACKEND_KIND"] == "fal":
        sessions = _fal_app(app, routes, options)
    else:
        sessions = _tool_app(app, routes, options)
    app[SESSIONS_KEY] = sessions

    async def cleanup(app):
        await sessions.close()

    app.on_shutdown.append(cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
