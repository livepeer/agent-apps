"""server — FastAPI app exposing every registered tool as ``POST /run/<name>``.

Tool authors construct ``ToolApp([tool1, tool2, ...])`` and assign it
to a module-level ``app`` so uvicorn can serve it. The adapter calls
each ``/run/<name>`` endpoint with ``{params, work_dir, auth}`` and
expects ``{output, metadata?}`` back (or an error envelope on failure).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterable

from .errors import ToolError
from .registry import ToolDef, get_registered_tools

logger = logging.getLogger(__name__)


class ToolApp:
    """FastAPI-style WSGI/ASGI app built from a list of registered tools.

    We intentionally don't import FastAPI/Starlette directly here — the
    tool-sdk stays dependency-light, and the adapter ships its own
    framework for the tool-host server. Instead, we expose enough
    structure that an outer FastAPI/Starlette wrapper can route to
    ``handle(name, body)``. The reference adapter wires this in.

    Tests instantiate ``ToolApp`` and call ``handle()`` directly.
    """

    def __init__(self, tools: Iterable[ToolDef] | None = None) -> None:
        # When no list is passed, pick up everything registered via @tool.
        # Useful for "import the tool module and call ToolApp()" usage.
        self._tools: dict[str, ToolDef] = {}
        chosen: Iterable[ToolDef] = tools if tools is not None else get_registered_tools()
        for t in chosen:
            if t.name in self._tools:
                raise ValueError(f"duplicate tool '{t.name}'")
            self._tools[t.name] = t

    @property
    def tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    def handle(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        """Process one ``/run/<name>`` invocation.

        ``body`` shape:

        .. code-block:: json

            {
              "params": { ... },
              "work_dir": "/shared/<job_id>",
              "auth": { "bearer": "sk_..." }
            }

        Returns the tool handler's dict (``{output, metadata?}``) on
        success, or raises ``ToolError`` on failure (caller catches and
        renders the error envelope).
        """
        td = self._tools.get(name)
        if td is None:
            raise ToolError(
                f"unknown tool '{name}' on this container; "
                f"registered tools: {sorted(self._tools.keys())}",
                status=404,
            )
        params = body.get("params") or {}
        work_dir_str = body.get("work_dir")
        if not work_dir_str:
            raise ToolError("missing 'work_dir' in request body", status=400)
        work_dir = Path(work_dir_str).resolve()
        if not work_dir.exists():
            work_dir.mkdir(parents=True, exist_ok=True)
        auth = body.get("auth") or {}

        td.validate(params)
        result = td.handler(params, work_dir, auth)

        if not isinstance(result, dict):
            raise ToolError(
                f"tool '{name}' returned an invalid result; "
                f"expected dict, got {type(result).__name__}",
                status=500,
            )

        # Two response shapes are accepted:
        #
        # 1. {output: "<rel-path>", metadata?}  — classic. Tool wrote
        #    a file under work_dir; adapter uploads it to GCS.
        #
        # 2. {passthrough_url: "https://...", metadata?}  — CDN-style.
        #    Tool already published the result to a public URL (Vercel
        #    Blob, Cloudflare R2, etc.). Adapter skips GCS upload and
        #    returns the passthrough URL directly.
        #
        # Exactly one of `output` / `passthrough_url` must be set.
        # See docs/cdn-as-capability-design-2026-05-21.md.
        has_output = "output" in result
        has_passthrough = "passthrough_url" in result
        if has_output == has_passthrough:
            raise ToolError(
                f"tool '{name}' must return exactly one of 'output' "
                f"or 'passthrough_url'; got both={has_output and has_passthrough}, "
                f"neither={not has_output and not has_passthrough}",
                status=500,
            )

        if has_passthrough:
            url = result["passthrough_url"]
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise ToolError(
                    f"tool '{name}' returned non-URL 'passthrough_url': {url!r}",
                    status=500,
                )
            # No file enforcement; the tool is its own uploader. Adapter
            # reads `passthrough_url` and skips its uploader.
            return {**result}

        # Classic output-file path.
        rel = result["output"]
        if not isinstance(rel, str):
            raise ToolError(
                f"tool '{name}' returned non-string 'output': {rel!r}",
                status=500,
            )
        out_path = (work_dir / rel).resolve()
        try:
            out_path.relative_to(work_dir)
        except ValueError as e:
            raise ToolError(
                f"tool '{name}' wrote outside work_dir: {rel}",
                status=500,
            ) from e
        if not out_path.exists():
            raise ToolError(
                f"tool '{name}' claimed output {rel} but file is missing",
                status=500,
            )
        # Tag the absolute path so the adapter can upload it without
        # re-resolving. Don't mutate the user's dict — copy.
        return {
            **result,
            "_output_abs_path": str(out_path),
        }

    def list_tools(self) -> list[dict[str, Any]]:
        """Manifest of every registered tool. Used by the adapter to
        populate ``/capabilities``.
        """
        return [
            {
                "name": t.name,
                "description": t.description,
                "schema": t.schema,
                **({"allOf": t.all_of} if t.all_of else {}),
            }
            for t in self._tools.values()
        ]
