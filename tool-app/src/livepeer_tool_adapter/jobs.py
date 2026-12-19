"""Tool jobs shared by the HTTP worker and supervised process deployments."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientTimeout

from livepeer_live_runner.artifacts import Artifacts, OversizedArtifact
from livepeer_live_runner.routes import submit_request
from livepeer_live_runner.sessions import Result

from .config import ToolCapability
from .uploader import DEFAULT_OUTPUT_PREFIX, resolve_output_prefix

logger = logging.getLogger(__name__)
MAX_UNITS_PER_CALL = 10_000
MAX_MANAGED_ARTIFACT_BYTES = 128 * 1024 * 1024


ToolExecutor = Callable[[ToolCapability, Any, Path, dict, Callable[..., None]], Awaitable[tuple[int, Any]]]


async def execute_http(get_session, timeout, cap, params, work_dir, auth, record_failure):
    session = await get_session()
    # Give the worker time to reap FFmpeg and return before the HTTP timeout.
    deadline = time.time() + timeout - min(5, timeout / 10)
    try:
        async with session.post(
            cap.container_url,
            json={"params": params, "work_dir": str(work_dir), "auth": auth},
            headers={"Livepeer-Tool-Deadline": str(deadline)},
            timeout=ClientTimeout(total=timeout),
        ) as response:
            status = response.status
            error = f"tool returned {status}"
            if status != 200 and not 400 <= status < 600:
                return 502, {"error": f"tool {cap.name} returned {status}"}
            if status != 200 and not (
                response.content_type == "application/json" or response.content_type.endswith("+json")
            ):
                return status, {"error": error}
            try:
                payload = await response.json()
            except TimeoutError:
                if status != 200:
                    return status, {"error": error}
                raise
            except (ValueError, ClientError):
                if status != 200:
                    return status, {"error": error}
                return 502, {"error": f"tool {cap.name} returned invalid JSON"}
    except TimeoutError:
        return 504, {"error": f"tool {cap.name} timed out"}
    except (ClientError, OSError) as exc:
        logger.error("tool %s call failed: %s", cap.name, exc)
        return 502, {"error": f"tool {cap.name} unreachable: {exc}"}
    finally:
        # Reclaim the worker's staging directory if it crashed before cleanup.
        scratch = work_dir.with_name(f".ffmpeg-{work_dir.name}")
        cleanup = asyncio.create_task(asyncio.to_thread(shutil.rmtree, scratch, ignore_errors=True))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise
    if status == 200:
        return status, payload
    logger.warning("tool %s returned %d: %s", cap.name, status, payload)
    message = payload.get("error") if isinstance(payload, dict) else None
    return status, {"error": message if isinstance(message, str) and message else error}


class ToolJob:
    def __init__(self, session_id, executor: ToolExecutor, jobs_dir, *, managed=False):
        self.session_id = session_id
        self.executor = executor
        self.jobs_dir = jobs_dir
        self.managed = managed
        self.artifacts = None
        self.failure_category = "exception"
        self.worker_exit_code = None

    def prepare(self, cap, body, auth, queued_at):
        if not isinstance(body, dict):
            return self._failed(cap, Result(400, {"error": "tool parameters must be a JSON object"}),
                                "invalid_parameters")
        return cap, body, auth, queued_at

    def _record_failure(self, category, worker_exit_code=None):
        self.failure_category = category
        self.worker_exit_code = worker_exit_code

    def _failed(self, cap, result, category=None):
        if self.managed:
            logger.warning("%s", json.dumps({
                "event": "ffmpeg_job_failed", "capability": cap.name, "session_id": self.session_id,
                "error_category": category or self.failure_category, "worker_exit_code": self.worker_exit_code,
                "http_status": result.status if type(result.status) is int else 500,
            }))
        return result

    async def run(self, payload, report_progress):
        cap, body, auth, queued_at = payload
        try:
            self.artifacts = Artifacts(self.jobs_dir)
            params = body.get("params") or body
            started = time.monotonic() if queued_at is None else queued_at
            status, output = await self.executor(cap, params, self.artifacts.work_dir, auth, self._record_failure)
            if status == 200:
                result = self._format(cap, output, started)
            elif status == 202:
                result = Result(502, {"error": f"tool {cap.name} returned 202"})
            else:
                result = Result(status, output)
        except Exception as exc:
            if not self.managed:
                logger.exception("tool %s failed", cap.name)
            elif isinstance(exc, TimeoutError):
                self._record_failure("worker_timeout")
            result = Result(500, {"error": f"tool {cap.name} failed: {exc}"})
        return result if result.status == 200 else self._failed(cap, result)

    async def cancel(self):
        if self.artifacts is not None:
            self.artifacts.cleanup()

    def _format(self, cap, output, started):
        name = cap.name
        passthrough_url = output.get("passthrough_url") if not self.managed else None
        output_prefix = DEFAULT_OUTPUT_PREFIX
        if passthrough_url:
            if not isinstance(passthrough_url, str) or not passthrough_url.startswith(("http://", "https://")):
                return Result(502, {"error": f"tool {name} returned malformed passthrough_url"})
            self.artifacts.cleanup()
            delivery = {"url": passthrough_url}
        else:
            if not self.managed:
                output_path = output.get("_output_abs_path")
                if not output_path:
                    return Result(502, {"error": f"tool {name} response missing output path or passthrough_url"})
            else:
                output_path = Path(output["_output_abs_path"])
            try:
                limit = MAX_MANAGED_ARTIFACT_BYTES if self.managed else None
                delivery = self.artifacts.manifest(Path(output_path), limit)
            except OversizedArtifact:
                return Result(502, {"error": "invalid or oversized tool output"})
            except (OSError, ValueError, TypeError) as exc:
                error = "invalid tool output" if self.managed else f"invalid tool output: {exc}"
                return Result(502, {"error": error})
            requested = output.get("output_prefix")
            output_prefix = resolve_output_prefix(requested)
            if not self.managed and requested is not None and requested != output_prefix:
                logger.warning("tool %s asked for output_prefix %r, which is not allowlisted; using %r",
                               name, requested, output_prefix)

        metadata = output.get("metadata", {})
        units = 1
        if not self.managed:
            metadata = metadata or {}
            try:
                units = max(1, int(metadata.get("units_metered", 1)))
            except (TypeError, ValueError):
                units = 1
            if units > MAX_UNITS_PER_CALL:
                logger.warning("capability '%s' reported units_metered=%d, clamping to %d",
                               name, units, MAX_UNITS_PER_CALL)
                units = MAX_UNITS_PER_CALL
        data = {
            **delivery,
            "capability": name,
            "kind": "tool",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "metadata": metadata,
            "units_metered": units,
            "unit_kind": cap.unit_kind,
        }
        # Managed registration prices come from the app definition.
        if not self.managed and cap.price_usd > 0:
            data["configured_fixed_price_usd"] = cap.price_usd
        if output_prefix != DEFAULT_OUTPUT_PREFIX:
            data["output_prefix"] = output_prefix
        return Result(200, {"data": data}, artifacts=self.artifacts)


async def submit_tool(request, sessions, cap, *, route, auth=None):
    def prepare(backend, body):
        queued_at = time.monotonic() if backend.managed else None
        return backend.prepare(cap, body, auth or {}, queued_at)

    return await submit_request(
        request, sessions, name=cap.name, route=route, prepare=prepare, invalid_json="Invalid JSON body",
    )
