"""FastAPI server that exposes every tool from ``tool_app`` at
``POST /run/<name>``. The adapter calls into these endpoints from
inside the same Compose network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import supervise, tool_app

logger = logging.getLogger(__name__)

DEFAULT_RUN_TIMEOUT_S = 1200
DEADLINE_HEADER = "Livepeer-Tool-Deadline"
_WORKER = [sys.executable, "-m", "livepeer_tool_ffmpeg.worker"]


@asynccontextmanager
async def _lifespan(app):
    concurrency = int(os.environ.get("FFMPEG_MAX_CONCURRENT_JOBS", "4"))
    if concurrency < 1:
        raise ValueError("FFMPEG_MAX_CONCURRENT_JOBS must be positive")
    app.state.slots = asyncio.Semaphore(concurrency)
    app.state.jobs = set()
    try:
        yield
    finally:
        await asyncio.gather(*app.state.jobs, return_exceptions=True)


app = FastAPI(
    title="livepeer-tool-ffmpeg",
    description="ffmpeg tool capabilities for Livepeer tool-host",
    version="0.1.0",
    lifespan=_lifespan,
)


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "tools": [t["name"] for t in tool_app.list_tools()],
    }


@app.get("/tools")
async def tools() -> dict:
    """Self-describing manifest the adapter calls during operator
    introspection (the `/admin/register-server` analog for tool
    containers).
    """
    return {"tools": tool_app.list_tools()}


@app.post("/run/{capability}")
async def run(capability: str, request: Request) -> JSONResponse:
    """Dispatch one ``/run/<capability>`` invocation through ToolApp.

    The body shape is fixed by the tool-sdk contract:
    ``{ params, work_dir, auth }``. The adapter sets every field; we
    don't need request-level validation here.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")

    deadline = request.headers.get(DEADLINE_HEADER)
    timeout = DEFAULT_RUN_TIMEOUT_S
    if deadline is not None:
        try:
            remaining = float(deadline) - time.time()
            if not math.isfinite(remaining):
                raise ValueError
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "invalid tool deadline"})
        timeout = min(timeout, remaining)

    timeout_response = JSONResponse(status_code=504, content={"error": "tool job timed out"})
    if timeout <= 0:
        return timeout_response
    execution = asyncio.create_task(
        _execute(capability, body, request.app.state.slots, staged=deadline is not None),
    )
    request.app.state.jobs.add(execution)
    execution.add_done_callback(request.app.state.jobs.discard)
    disconnect = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            (execution, disconnect), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            return timeout_response
        if disconnect in done:
            return JSONResponse(status_code=499, content={"error": "tool request disconnected"})
        status, result = await execution
        return JSONResponse(status_code=status, content=result)
    except Exception:
        logger.exception("failed to run tool %s", capability)
        return JSONResponse(status_code=500, content={"error": "tool job failed"})
    finally:
        execution.cancel()
        disconnect.cancel()
        await asyncio.gather(execution, disconnect, return_exceptions=True)


async def _wait_for_disconnect(request):
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _execute(capability, body, slots, *, staged):
    async with slots:
        if not staged or not isinstance(body, dict) or not body.get("work_dir"):
            return await _invoke(capability, body)

        # The adapter may remove its directory as soon as it closes the
        # connection. Keep writes separate and promote only into an existing job.
        work_dir = Path(body["work_dir"]).resolve()
        scratch = work_dir.with_name(f".ffmpeg-{work_dir.name}")
        scratch.mkdir(mode=0o700)
        try:
            status, result = await _invoke(capability, dict(body, work_dir=str(scratch)))
            if status == 200 and "_output_abs_path" in result:
                output = Path(result["_output_abs_path"])
                destination = work_dir / output.name
                output.replace(destination)
                result["_output_abs_path"] = str(destination)
            return status, result
        finally:
            await supervise.finish_cleanup(asyncio.to_thread(shutil.rmtree, scratch, ignore_errors=True))


async def _invoke(capability, body):
    # _execute owns the combined queue and execution timeout.
    code, output = await supervise.run(
        _WORKER, json.dumps([capability, body]).encode(), None, stderr=None,
    )
    if code:
        logger.warning("tool %s worker exited with status %d", capability, code)
        return 502, {"error": "tool worker failed"}
    return json.loads(output)


def cli() -> None:
    """Console-script entry point. Reads PORT/HOST from env."""
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    log_level = os.environ.get("LOG_LEVEL", "info").lower()

    logging.basicConfig(
        level=log_level.upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    uvicorn.run(
        "livepeer_tool_ffmpeg.server:app",
        host=host,
        port=port,
        log_level=log_level,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    cli()
