"""Dispatch tools and retain session artifacts for the SDK to download and publish."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import shutil
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Optional

from aiohttp import ClientSession, web

from livepeer_live_runner.routes import add_routes
from livepeer_live_runner.sessions import JOB_HEADER, STANDALONE_APP_PREFIX, AppRoute, Sessions

from .config import AdapterConfig, ToolCapability
from .mcp_bridge import McpBridgeError, invoke_mcp, resolve_upstream_key
from .jobs import ToolJob, execute_http, submit_tool

logger = logging.getLogger(__name__)

# Where the admin audit ledger writes. One JSON line per admin event.
# Used by livepeer-admin audit tail / livepeer-admin pricing audit.
ADMIN_AUDIT_PATH = Path(os.environ.get("ADMIN_AUDIT_PATH", "/var/log/tool-adapter-admin.jsonl"))


class ProxyServer:
    def __init__(
        self,
        config: AdapterConfig,
        session: Optional[ClientSession] = None,
    ) -> None:
        self._config = config
        self._session = session
        self._owns_session = session is None
        self._jobs_dir = Path(config.shared_volume).resolve() / ".tool-jobs"
        # File-producing tools require a reserved persistent session.
        executor = partial(
            execute_http, self._get_session, config.http_backend_timeout or config.backend_timeout,
        )
        def create_job(sid, name):
            self._tool_capability(name)
            return ToolJob(sid, executor, self._jobs_dir)

        self.sessions = Sessions(config.lr_lease_s, create_job)
        self._app = web.Application()
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_get("/capabilities", self._handle_list_capabilities)
        self._app.router.add_post("/inference/{capability}", self._handle_inference)
        self._tool_route = AppRoute(
            self._tool_offering, STANDALONE_APP_PREFIX + "/{offering:[a-f0-9]+}",
        )
        add_routes(self._app, self.sessions, route=self._tool_route, artifacts=True)
        self._app.router.add_post(self._tool_route.path + "/{capability}", self._handle_tool)
        self._app.router.add_post(self._tool_route.path + "/inference/{capability}", self._handle_tool)
        self._app.router.add_post("/{capability}", self._handle_inference)
        # Admin surface — ADMIN_BEARER-gated. See docs/pricing-v1/
        # admin-bearer-rotation-runbook.md (storyboard-a3) for rotation flow.
        self._app.router.add_get("/admin/capabilities", self._handle_admin_list)
        self._app.router.add_post("/admin/capabilities", self._handle_admin_create)
        self._app.router.add_patch("/admin/capabilities/{capability}", self._handle_admin_patch)
        self._app.router.add_delete("/admin/capabilities/{capability}", self._handle_admin_delete)
        self._app.router.add_post("/admin/reload", self._handle_admin_reload)
        self._runner: Optional[web.AppRunner] = None
        self._healthy = True
        # Re-registration hook — main.py sets this so admin mutations can
        # trigger a re-registration with the orch without a process restart.
        self._on_capabilities_changed: Optional[callable] = None  # type: ignore[assignment]

    @property
    def app(self) -> web.Application:
        return self._app

    async def _get_session(self) -> ClientSession:
        if self._session is None or self._session.closed:
            self._session = ClientSession()
            self._owns_session = True
        return self._session

    async def _handle_health(self, request: web.Request) -> web.Response:
        if self._healthy:
            return web.json_response(
                {"status": "healthy", "kind": "tool", "tools": [c.name for c in self._config.get_capabilities()]}
            )
        return web.json_response({"status": "unhealthy"}, status=503)

    async def _handle_list_capabilities(self, request: web.Request) -> web.Response:
        caps = [c.to_display_dict() for c in self._config.get_capabilities()]
        return web.json_response({"capabilities": caps})

    # ---------------- admin surface ----------------

    def _require_admin(self, request: web.Request) -> Optional[web.Response]:
        """Return a 401/503 web.Response if the admin bearer is missing/invalid.

        Returns None if auth is OK and the request may proceed.

        Uses ``hmac.compare_digest`` so the comparison is constant-time —
        a byte-by-byte `!=` would leak the token prefix to a network
        attacker, and this endpoint is reachable from anywhere the
        adapter is.
        """
        expected = self._config.admin_bearer
        if not expected:
            return web.json_response(
                {"error": "admin surface disabled (ADMIN_BEARER not set)"},
                status=503,
            )
        provided = request.headers.get("Authorization", "")
        if not provided.startswith("Bearer "):
            return web.json_response({"error": "missing Bearer token"}, status=401)
        if not hmac.compare_digest(provided[7:].encode("utf-8"), expected.encode("utf-8")):
            return web.json_response({"error": "invalid admin bearer"}, status=401)
        return None

    def _audit(self, event: str, **fields: Any) -> None:  # type: ignore[name-defined]
        try:
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event,
                **fields,
            }
            ADMIN_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
            with ADMIN_AUDIT_PATH.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as e:
            # Audit failures must never break the admin op — log loudly
            # but proceed. Ops will notice via missing audit entries.
            logger.warning("audit write failed: %s", e)

    async def _handle_admin_list(self, request: web.Request) -> web.Response:
        unauth = self._require_admin(request)
        if unauth is not None:
            return unauth
        # Same shape as /capabilities, but includes internal-only fields
        # like upstream_cost_usd / margin_pct that public clients don't need.
        caps = [c.to_display_dict() for c in self._config.get_capabilities()]
        return web.json_response({"capabilities": caps})

    async def _handle_admin_create(self, request: web.Request) -> web.Response:
        unauth = self._require_admin(request)
        if unauth is not None:
            return unauth
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            cap = ToolCapability.from_dict(body)
        except Exception as e:
            return web.json_response({"error": f"invalid capability: {e}"}, status=400)
        if self._config.get_capability(cap.name) is not None:
            return web.json_response(
                {"error": f"capability '{cap.name}' already exists; use PATCH"},
                status=409,
            )
        self._config.capabilities.append(cap)
        self._audit("capability_create", name=cap.name, kind=cap.kind, by=self._operator(request))
        await self._notify_capabilities_changed()
        return web.json_response({"capability": cap.to_display_dict()}, status=201)

    # Each PATCH-able field has a coercer matching ToolCapability.from_dict.
    # Without this, raw JSON values flow straight to setattr — an operator
    # typo could set capacity="lots" and the next re-register cycle would
    # either reject the cap (loss of service) or send garbage to the orch.
    _PATCH_COERCERS: dict[str, Any] = {
        "capacity": int,
        "price_per_unit": int,
        "price_scaling": int,
        "pixels_per_unit": int,
        "display_price_usd": float,
        "upstream_cost_usd": lambda v: None if v is None else float(v),
        "margin_pct": lambda v: None if v is None else float(v),
        "unit_kind": str,
        "display_unit": str,
        "description": str,
        "tier": lambda v: None if v is None else str(v),
        "upstream_provider": lambda v: None if v is None else str(v),
    }

    async def _handle_admin_patch(self, request: web.Request) -> web.Response:
        unauth = self._require_admin(request)
        if unauth is not None:
            return unauth
        cap_name = request.match_info["capability"]
        cap = self._config.get_capability(cap_name)
        if cap is None:
            return web.json_response({"error": f"unknown capability '{cap_name}'"}, status=404)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)

        # Allow mutating only the safe subset: pricing + capacity + tier.
        # The runtime can't change the container/endpoint without a redeploy.
        diff: dict[str, Any] = {}
        for k, coercer in self._PATCH_COERCERS.items():
            if k not in body:
                continue
            try:
                new = coercer(body[k])
            except (TypeError, ValueError) as e:
                return web.json_response(
                    {"error": f"field '{k}' invalid value {body[k]!r}: {e}"},
                    status=400,
                )
            old = getattr(cap, k, None)
            if old != new:
                diff[k] = {"old": old, "new": new}
                setattr(cap, k, new)

        # Re-check the cap is still in the live list — a concurrent
        # admin /reload or DELETE could have replaced the list while we
        # awaited request.json(). Silent loss of audit truth otherwise.
        if self._config.get_capability(cap_name) is not cap:
            return web.json_response(
                {"error": f"capability '{cap_name}' was concurrently mutated; retry"},
                status=409,
            )

        if not diff:
            return web.json_response({"capability": cap.to_display_dict(), "changed": False})

        self._audit(
            "capability_patch", name=cap.name, diff=diff, by=self._operator(request),
        )
        await self._notify_capabilities_changed()
        return web.json_response({"capability": cap.to_display_dict(), "changed": True, "diff": diff})

    async def _handle_admin_delete(self, request: web.Request) -> web.Response:
        unauth = self._require_admin(request)
        if unauth is not None:
            return unauth
        cap_name = request.match_info["capability"]
        cap = self._config.get_capability(cap_name)
        if cap is None:
            return web.json_response({"error": f"unknown capability '{cap_name}'"}, status=404)
        self._config.capabilities = [c for c in self._config.capabilities if c.name != cap_name]
        self._audit("capability_delete", name=cap_name, by=self._operator(request))
        await self._notify_capabilities_changed()
        return web.json_response({"deleted": cap_name})

    async def _handle_admin_reload(self, request: web.Request) -> web.Response:
        """Force a re-read of CAPABILITIES_JSON from env without restart."""
        unauth = self._require_admin(request)
        if unauth is not None:
            return unauth
        try:
            new_cfg = AdapterConfig.from_env()
        except Exception as e:
            return web.json_response({"error": f"reload failed: {e}"}, status=500)
        old_names = {c.name for c in self._config.capabilities}
        new_names = {c.name for c in new_cfg.capabilities}
        self._config.capabilities = new_cfg.capabilities
        added = sorted(new_names - old_names)
        removed = sorted(old_names - new_names)
        self._audit(
            "capabilities_reload", added=added, removed=removed,
            total=len(new_cfg.capabilities), by=self._operator(request),
        )
        await self._notify_capabilities_changed()
        return web.json_response({"added": added, "removed": removed, "total": len(new_cfg.capabilities)})

    def _operator(self, request: web.Request) -> str:
        # Operator identity for audit. X-Operator header is set by livepeer-admin
        # CLI; falls back to the remote IP if unset (less useful but non-empty).
        return request.headers.get("X-Operator") or request.remote or "unknown"

    async def _notify_capabilities_changed(self) -> None:
        if self._on_capabilities_changed is None:
            return
        try:
            result = self._on_capabilities_changed()
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.warning("capabilities-changed callback failed: %s", e)

    # ---------------- end admin surface ----------------

    @staticmethod
    def _tool_offering(request: web.Request) -> str:
        try:
            return bytes.fromhex(request.match_info["offering"]).decode()
        except ValueError:
            raise web.HTTPNotFound(text="session not found") from None

    def _tool_capability(self, name: str) -> ToolCapability:
        cap = self._config.get_capability(name)
        if cap is None or cap.kind != "tool":
            raise web.HTTPNotFound(text="session not found")
        return cap

    async def _handle_tool(self, request: web.Request) -> web.Response:
        cap = self._tool_capability(request.match_info["capability"])
        return await submit_tool(request, self.sessions, cap, route=self._tool_route, auth=self._auth(request))

    async def _handle_inference(self, request: web.Request) -> web.Response:
        cap_name = request.match_info["capability"]
        cap = self._config.get_capability(cap_name)
        if cap is None:
            return web.json_response(
                {"error": f"unknown capability '{cap_name}'"},
                status=404,
            )

        if cap.kind == "tool":
            return web.json_response({"error": "tool calls require a persistent session"}, status=400)
        if JOB_HEADER in request.headers:
            raise web.HTTPNotFound(text="session not found")

        # Read request body. The orch forwards storyboard's params dict
        # plus any auth metadata as JSON.
        try:
            body_in = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        # MCP-bridge path — invoke an upstream MCP server (e.g.
        # ComfyUI Cloud) over JSON-RPC instead of a local tool container.
        # Returns early with the bridge response shape.
        if cap.kind == "mcp":
            params = body_in.get("params") or body_in or {}
            session = await self._get_session()
            return await self._handle_mcp_inference(cap, params, request, session, t0=time.time())

        return web.json_response({"error": "unsupported capability kind"}, status=400)

    @staticmethod
    def _auth(request: web.Request) -> dict:
        # Tools may need the bearer for SSRF-guarded fetches of inputs.
        # Tool-side opt-in only — bridge passes when capability declares
        # requires_auth: true. We forward whatever auth header is
        # present unconditionally to keep the adapter dumb.
        auth: dict = {}
        if "Authorization" in request.headers:
            auth["bearer"] = request.headers["Authorization"]
        return auth

    async def _handle_mcp_inference(
        self,
        cap: ToolCapability,
        params: dict[str, Any],
        request: web.Request,
        session: ClientSession,
        t0: float,
    ) -> web.Response:
        """Route a ``kind: "mcp"`` capability to its upstream MCP server.

        The bridge:
          1. Resolves the user/operator credential for the upstream.
          2. Calls ``tools/call`` on the upstream MCP server.
          3. Returns the result content blocks to the caller.

        Output uploads (if the upstream returns binary content) are
        deferred to a future iteration — the current MCP servers we
        bridge (ComfyUI Cloud, Slack, Drive, Linear, Notion) return
        either URLs or text, both of which are returned inline.
        """
        if not cap.mcp_server or not cap.mcp_tool:
            return web.json_response(
                {"error": f"capability '{cap.name}' kind=mcp but mcp_server/mcp_tool unset"},
                status=500,
            )

        key = resolve_upstream_key(cap.mcp_server, request)
        if not key and (cap.auth_strategy or "api_key_header") != "none":
            return web.json_response(
                {
                    "error": (
                        f"capability '{cap.name}' needs an upstream MCP key. "
                        f"Provide via X-MCP-Key-<host> on the inbound request "
                        f"or set the operator-side env var."
                    ),
                    "auth_required": True,
                    "auth_header": cap.auth_header or "X-API-Key",
                    "mcp_server": cap.mcp_server,
                },
                status=401,
            )

        try:
            # Phase 1 — submit / synchronous call.
            result = await invoke_mcp(
                session,
                cap.mcp_server,
                cap.mcp_tool,
                params,
                key,
                auth_header=cap.auth_header or "X-API-Key",
                timeout_s=self._config.backend_timeout,
            )

            # Phase 2 — async polling, if the capability declares it.
            # Comfy Cloud (and any future async MCP service) returns a
            # job_id from submit_workflow; we poll get_job_status until
            # terminal, then optionally call get_output for the final.
            if cap.mcp_poll_tool:
                from .mcp_bridge import _extract_job_id, poll_until_terminal
                job_id = _extract_job_id(result)
                if not job_id:
                    # No job_id → either the upstream returned the
                    # final output inline, or the contract is broken.
                    # Treat as terminal and return result as-is.
                    logger.info(
                        "MCP %s submit returned no job_id; assuming inline result",
                        cap.name,
                    )
                else:
                    logger.info(
                        "MCP %s submit returned job_id=%s; polling %s every %ds (timeout %ds)",
                        cap.name, job_id, cap.mcp_poll_tool,
                        cap.mcp_poll_interval_s, cap.mcp_poll_timeout_s,
                    )
                    result = await poll_until_terminal(
                        session,
                        cap.mcp_server,
                        cap.mcp_poll_tool,
                        {"job_id": job_id},
                        key,
                        auth_header=cap.auth_header or "X-API-Key",
                        interval_s=cap.mcp_poll_interval_s,
                        timeout_s=cap.mcp_poll_timeout_s,
                    )

                    # Phase 3 — fetch final output, if separate from poll.
                    if cap.mcp_fetch_tool:
                        result = await invoke_mcp(
                            session,
                            cap.mcp_server,
                            cap.mcp_fetch_tool,
                            {"job_id": job_id},
                            key,
                            auth_header=cap.auth_header or "X-API-Key",
                            timeout_s=self._config.backend_timeout,
                        )
        except McpBridgeError as e:
            logger.warning("MCP bridge %s failed: %s", cap.name, e)
            return web.json_response({"error": str(e)}, status=502)

        elapsed_ms = int((time.time() - t0) * 1000)
        return web.json_response(
            {
                "data": {
                    "capability": cap.name,
                    "kind": "mcp",
                    "mcp_server": cap.mcp_server,
                    "mcp_tool": cap.mcp_tool,
                    "elapsed_ms": elapsed_ms,
                    "result": result,
                    "units_metered": 1,
                    "unit_kind": cap.unit_kind,
                }
            }
        )

    async def start(self) -> None:
        # Sessions are in memory. After a restart none of these directories is live.
        if self._jobs_dir.is_symlink():
            raise RuntimeError("tool job directory must not be a symlink")
        shutil.rmtree(self._jobs_dir, ignore_errors=True)
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(
            self._runner, self._config.adapter_host, self._config.adapter_port
        )
        await site.start()
        logger.info(
            "tool-adapter listening on %s:%d",
            self._config.adapter_host,
            self._config.adapter_port,
        )

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()
