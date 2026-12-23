"""Serve the routes bundled with the managed agent apps."""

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
    # fal.toml lists each model's size variants (LPA-819) as apps of their own. With FAL_SIZE_VARIANTS unset the
    # host behaves as on agent-apps main (managed_variants); set, it runs the fleet's phase-2 check.
    models = fal_app._load_models(HERE / "models.json")
    if fal_app.size_variants_enabled():
        full = fal_app.with_variants(models)
    else:
        full = fal_app.managed_variants(models)
    # The shared price-step apps (LPA-819 d2) the bundled models.json lists, as fal.toml lists them (generate.py).
    # They run only the models this host serves: LR_FAL_MODELS, which fal.toml sets to the models it lists and an
    # operator who removes a model's apps removes from it too. The image's routes list every model, so they cannot
    # tell. Unset, the shared apps run no model (every job refused before fal; review 2026-12-17).
    offered = {name: meta for name, meta in full.items() if fal_app.app_id_for(name, meta) in names}
    full = fal_app.with_shared(offered, fal_app.load_shared(HERE / "models.json"), served_models(), always=True)
    catalog = {name: meta for name, meta in full.items() if fal_app.app_id_for(name, meta) in names}
    if len(catalog) != len(names):
        raise RuntimeError("Fal catalog does not match Runtime apps")
    sessions = fal_app.fal_sessions(catalog, capacities=fal_app.model_capacities(models), **options)
    for route in routes:
        fal_app.add_fal_routes(app, sessions, route)
    return sessions


FAL_MODELS_ENV = "LR_FAL_MODELS"


def served_models() -> set[str]:
    """The capabilities this host serves (LR_FAL_MODELS, comma-separated), the only ones its shared apps run."""
    raw = os.environ.get(FAL_MODELS_ENV)
    if raw is None:
        import fal_app

        fal_app.log.error("%s is unset: the shared price-step apps refuse every job on this host", FAL_MODELS_ENV)
        return set()
    return {name.strip() for name in raw.split(",") if name.strip()}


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


def load_config(kind):
    return json.loads((HERE / "app-config.json").read_text())[kind]


def create_app():
    kind = os.environ["BACKEND_KIND"]
    config = load_config(kind)
    routes = [ManagedRoute(**route) for route in config["routes"]]
    options = {
        "capacity": config["capacity"],
        "history_limit": int(os.environ.get("LR_APP_SESSION_HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT)),
    }
    daydream_key = os.environ.get("DAYDREAM_API_KEY", "").strip() if kind in ("daydream", "daydream-livepeer") else None
    if daydream_key and not all("!" <= char <= "~" for char in daydream_key):
        daydream_key = ""

    async def health(request):
        if daydream_key == "":
            return web.json_response({"status": "unconfigured"}, status=503)
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/health", health, allow_head=False)
    if kind == "fal":
        sessions = _fal_app(app, routes, options)
    elif daydream_key is not None:
        from daydream import LIVEPEER_APP, MUSIC_APP, add_daydream_app

        name = MUSIC_APP if kind == "daydream" else LIVEPEER_APP
        if len(routes) != 1 or routes[0].name != name:
            raise RuntimeError(f"Daydream requires the {name} Runtime app")
        sessions = add_daydream_app(app, routes[0], options, daydream_key)
    else:
        sessions = _tool_app(app, routes, options)
    app[SESSIONS_KEY] = sessions

    async def cleanup(app):
        await sessions.close()

    app.on_shutdown.append(cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
