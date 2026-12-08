"""livepeer_tool_sdk — minimal helpers for authoring a Livepeer tool capability.

Tool authors implement a single Python function per capability and decorate
it with ``@tool(...)``. The SDK handles request validation, input fetching
(with SSRF guards), output-path validation, and the FastAPI exposure that
the ``livepeer-tool-adapter`` calls into.

Example
-------

.. code-block:: python

    from livepeer_tool_sdk import tool, ToolApp, sdk

    @tool(
        "ffmpeg-concat",
        schema={
            "clips": {"type": "array", "items": "url", "min": 2, "max": 30},
            "transition": {
                "type": "string",
                "enum": ["cut", "crossfade-300", "fade-black"],
                "default": "cut",
            },
        },
    )
    def concat(params, work_dir, auth):
        inputs = sdk.fetch_inputs(params["clips"], work_dir)
        output = work_dir / "out.mp4"
        sdk.run_ffmpeg([
            "-y", *sdk.flat_concat_args(inputs, params["transition"]),
            "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
            str(output),
        ])
        return {"output": "out.mp4", "metadata": {"format": "mp4"}}

    app = ToolApp([concat])

The adapter then calls this container at ``POST /run/ffmpeg-concat`` with
``{"params": {...}, "work_dir": "/shared/<job_id>", "auth": {...}}``.
"""

from .errors import ToolError
from .registry import ToolDef, tool
from .server import ToolApp
from . import sdk

__all__ = ["ToolApp", "ToolDef", "ToolError", "sdk", "tool"]
