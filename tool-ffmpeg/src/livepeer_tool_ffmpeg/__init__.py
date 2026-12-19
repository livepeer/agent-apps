"""livepeer-tool-ffmpeg — first reference tool container for the
Livepeer tool-host stack.

Implements ffmpeg-based capabilities — the "stitch the AI clips into a
deliverable" workhorse. Built on top of livepeer-tool-sdk; the adapter
calls into ``app`` (a starlette/FastAPI app) which dispatches per
``ToolApp.handle()``.
"""

from .tools import ffmpeg_concat  # noqa: F401 — registers the @tool
from .regional import ffmpeg_masked_composite, ffmpeg_retime  # noqa: F401

# Importing tools above triggers @tool decorator side effects.
# Construct ToolApp at module level so the FastAPI server can find it.
from livepeer_tool_sdk import ToolApp

tool_app = ToolApp()  # Picks up everything @tool-decorated above.

__version__ = "0.1.0"
