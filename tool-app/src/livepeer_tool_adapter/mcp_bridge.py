"""MCP bridge — route `kind: "mcp"` capabilities to upstream MCP servers
over JSON-RPC/HTTP.

This is the third capability kind alongside ``ai`` (fal/Gemini) and
``tool`` (Docker tool-host containers). It lets the orchestrator
expose remote MCP servers (ComfyUI Cloud, Slack, Drive, Notion, etc.)
as Livepeer capabilities so clients use the same /inference envelope
and payment-ticket flow regardless of where the work runs.

Capability config (one entry in CAPABILITIES_JSON):

    {
      "name": "comfy-workflow",
      "kind": "mcp",
      "container": "mcp-comfyui",
      "endpoint": "/submit_workflow",
      "capacity": 4,
      "price_per_unit": ...,
      "mcp_server": "https://cloud.comfy.org/mcp",
      "mcp_tool": "submit_workflow",
      "auth_strategy": "api_key_header",
      "auth_header": "X-API-Key"
    }

The user's MCP key (e.g. ComfyUI Cloud API key) is provided per-request
via the ``X-MCP-Key-<server-id>`` header forwarded by the SDK. First-call
OAuth-style handoff is handled by the SDK; this module assumes the key
is in the request header.

For shared/operator-supplied MCP servers (where the orch operator pays
the upstream bill), the key may also be configured via the
``MCP_<SERVER_ID>_KEY`` env var on the adapter; the per-request header
takes precedence so end-users can BYO key for higher quotas.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any, Optional

from aiohttp import ClientSession, ClientTimeout, web

logger = logging.getLogger(__name__)


class McpBridgeError(Exception):
    """Raised when the upstream MCP server returns an error or is unreachable."""


def _host_slug(mcp_server: str) -> str:
    """Derive a hostname-only slug, stripping scheme + path + port.

    Both the inbound header name (``X-MCP-Key-<slug>``) and the
    operator env var (``MCP_<SLUG>_KEY``) derive from this slug, so
    they must agree across paths.

    Strips port deliberately: ``:`` is invalid in HTTP header field-
    names per RFC 7230 — ``X-MCP-Key-cloud.comfy.org:8080`` would be
    rejected by aiohttp at parse time and the user-supplied-key path
    would silently fall through to the env-var path. Env-var names
    also can't contain ``:``. Stripping port keeps both consistent.

    Example: ``https://cloud.comfy.org:8080/mcp`` -> ``cloud.comfy.org``.
    """
    host = mcp_server.split("://", 1)[-1].split("/", 1)[0]
    return host.split(":", 1)[0]


def _server_env_key(mcp_server: str) -> str:
    """Derive an env-var name from an MCP server URL.

    ``https://cloud.comfy.org/mcp`` -> ``MCP_CLOUD_COMFY_ORG_KEY``
    ``https://example.com:8080/mcp`` -> ``MCP_EXAMPLE_COM_KEY``
    """
    safe = _host_slug(mcp_server).upper().replace(".", "_").replace("-", "_")
    return f"MCP_{safe}_KEY"


def resolve_upstream_key(mcp_server: str, request: web.Request) -> Optional[str]:
    """Resolve the auth credential for an upstream MCP server.

    Priority:
      1. ``X-MCP-Key-<host>`` header on the inbound request (user-supplied).
      2. ``MCP_<HOST>_KEY`` env var on the adapter (operator-supplied).
      3. None — caller decides whether to fail or proceed unauth'd.
    """
    header_name = f"X-MCP-Key-{_host_slug(mcp_server)}"
    user_key = request.headers.get(header_name)
    if user_key:
        return user_key
    return os.environ.get(_server_env_key(mcp_server))


async def invoke_mcp(
    session: ClientSession,
    mcp_server: str,
    mcp_tool: str,
    params: dict[str, Any],
    key: Optional[str],
    auth_header: str = "X-API-Key",
    timeout_s: int = 300,
) -> dict[str, Any]:
    """Call ``tools/call`` on an upstream MCP server over JSON-RPC/HTTP.

    Returns the unwrapped ``result.content[*]`` payload — typically a
    list of ``{"type": "text" | "image", ...}`` blocks per the MCP spec.

    Raises :class:`McpBridgeError` on transport failure or RPC error.
    """
    if not mcp_server or not mcp_tool:
        raise McpBridgeError("mcp_server and mcp_tool are required")

    rpc_id = uuid.uuid4().hex[:12]
    body = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": mcp_tool, "arguments": params},
    }
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if key:
        # ComfyUI Cloud uses X-API-Key. Other MCP servers may use
        # Authorization Bearer. The capability declares which.
        if auth_header.lower() == "authorization":
            headers["Authorization"] = f"Bearer {key}"
        else:
            headers[auth_header] = key

    try:
        timeout = ClientTimeout(total=timeout_s)
        async with session.post(mcp_server, json=body, headers=headers, timeout=timeout) as resp:
            if resp.status == 401 or resp.status == 403:
                raise McpBridgeError(
                    f"MCP server {mcp_server} rejected credentials (HTTP {resp.status}). "
                    f"Pass a valid {auth_header} via X-MCP-Key-<host> on the inbound request "
                    f"or set {_server_env_key(mcp_server)} on the adapter."
                )
            if resp.status >= 500:
                raise McpBridgeError(
                    f"MCP server {mcp_server} returned {resp.status}; upstream may be down"
                )
            payload = await resp.json()
    except McpBridgeError:
        raise
    except Exception as e:
        raise McpBridgeError(f"MCP server {mcp_server} unreachable: {e}") from e

    if "error" in payload and payload["error"]:
        err = payload["error"]
        # Strict JSON-RPC says `error` is an object with a `message`
        # field, but real-world servers sometimes return a bare string.
        # Guard so a string `err` doesn't raise AttributeError on
        # err.get(), which would surface as a generic 500 instead of
        # the intended 502 with the upstream message.
        msg = err.get("message") if isinstance(err, dict) else err
        raise McpBridgeError(f"MCP RPC error from {mcp_tool}: {msg}")

    result = payload.get("result")
    if not isinstance(result, dict):
        raise McpBridgeError(f"MCP response missing result: {payload!r}")
    return result


# ── Async-polling helpers (2026-05-22) ─────────────────────────────
#
# ComfyUI Cloud and other "submit returns job_id, poll returns
# terminal" MCP services need a thin polling envelope. This is
# upstream-agnostic — the capability declares which tool names play
# which roles (submit / poll / fetch), and these helpers handle the
# loop. Reusable for any future async MCP capability.

# Terminal status values across MCP servers we plan to bridge.
# Comfy Cloud uses {pending, running, success, failed, cancelled}.
# Servers that return non-string status (numeric codes, enums) need
# a per-capability translator — out of scope; the simple normalize
# below covers the common case.
_TERMINAL_STATUSES = frozenset({
    "success", "succeeded", "complete", "completed", "done",
    "failed", "failure", "error", "cancelled", "canceled", "timeout",
})
_FAILURE_STATUSES = frozenset({
    "failed", "failure", "error", "cancelled", "canceled", "timeout",
})


def _extract_status(result: dict[str, Any]) -> tuple[Optional[str], dict[str, Any]]:
    """Pull a status string + the rest of the payload out of an MCP
    poll-tool response. Servers vary in shape:
      - {status: "running", ...}                    — Comfy Cloud, simplest
      - {content: [{type:"text", text:"{...JSON...}"}]} — MCP spec wrap
      - {result: {status: "..."}, ...}              — some bridges
    We unwrap the first two and bail if status isn't a string.
    """
    # Direct
    s = result.get("status")
    if isinstance(s, str):
        return s.lower(), result

    # MCP spec wrap: result.content[0].text holds a JSON-string body
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict):
            txt = first.get("text")
            if isinstance(txt, str):
                # Best-effort JSON parse; many servers return raw JSON.
                try:
                    import json
                    inner = json.loads(txt)
                    if isinstance(inner, dict):
                        inner_s = inner.get("status")
                        if isinstance(inner_s, str):
                            return inner_s.lower(), inner
                except Exception:
                    pass

    # Nested result.status
    inner = result.get("result")
    if isinstance(inner, dict):
        s2 = inner.get("status")
        if isinstance(s2, str):
            return s2.lower(), inner

    return None, result


async def poll_until_terminal(
    session: ClientSession,
    mcp_server: str,
    mcp_poll_tool: str,
    poll_params: dict[str, Any],
    key: Optional[str],
    *,
    auth_header: str = "X-API-Key",
    interval_s: int = 5,
    timeout_s: int = 600,
) -> dict[str, Any]:
    """Call ``mcp_poll_tool`` repeatedly with ``poll_params`` until the
    response status is terminal. Returns the final response.

    Raises :class:`McpBridgeError` on timeout, failure status, or
    repeated polling errors (3 consecutive transient failures).
    """
    deadline = time.time() + timeout_s
    failures = 0
    while True:
        if time.time() > deadline:
            raise McpBridgeError(
                f"MCP poll {mcp_poll_tool} did not reach terminal status "
                f"within {timeout_s}s"
            )

        try:
            result = await invoke_mcp(
                session,
                mcp_server,
                mcp_poll_tool,
                poll_params,
                key,
                auth_header=auth_header,
                timeout_s=min(60, max(10, interval_s * 2)),
            )
            failures = 0
        except McpBridgeError as e:
            # Transient. Retry a couple times before giving up so a
            # blip on the upstream doesn't lose a long-running job.
            failures += 1
            if failures >= 3:
                raise McpBridgeError(
                    f"MCP poll {mcp_poll_tool} failed 3 consecutive times: {e}"
                ) from e
            logger.warning(
                "MCP poll %s transient failure (%d/3): %s",
                mcp_poll_tool, failures, e,
            )
            await asyncio.sleep(interval_s)
            continue

        status, inner = _extract_status(result)
        if status is None:
            # No status field at all — treat as terminal (some MCPs
            # return the result inline rather than report progress).
            return result
        if status in _FAILURE_STATUSES:
            raise McpBridgeError(
                f"MCP job reported failure status={status!r}: {inner!r}"
            )
        if status in _TERMINAL_STATUSES:
            return result

        await asyncio.sleep(interval_s)


def _extract_job_id(result: dict[str, Any]) -> Optional[str]:
    """Pull a job_id out of an MCP submit response. Same unwrap ladder
    as _extract_status — direct field, content[0].text JSON, nested
    result.

    Returns None when nothing matches; caller decides whether to
    treat that as "no polling needed" (result is already the final
    output) or as an error.
    """
    for key_name in ("job_id", "id", "task_id", "request_id"):
        v = result.get(key_name)
        if isinstance(v, str) and v:
            return v
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict):
            txt = first.get("text")
            if isinstance(txt, str):
                try:
                    import json
                    inner = json.loads(txt)
                    if isinstance(inner, dict):
                        for key_name in ("job_id", "id", "task_id", "request_id"):
                            v = inner.get(key_name)
                            if isinstance(v, str) and v:
                                return v
                except Exception:
                    pass
    inner = result.get("result")
    if isinstance(inner, dict):
        for key_name in ("job_id", "id", "task_id", "request_id"):
            v = inner.get(key_name)
            if isinstance(v, str) and v:
                return v
    return None
