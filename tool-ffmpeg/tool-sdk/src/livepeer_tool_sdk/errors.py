"""Error types tools raise to surface failures to the adapter.

The adapter packages these into a Livepeer ``/inference`` error envelope
matching the existing ``extractFalError`` shape on the storyboard side, so
tool failures and AI failures render identically to the agent.
"""

from __future__ import annotations


class ToolError(Exception):
    """Tool-side failure. Surfaces to the adapter's error envelope.

    Parameters
    ----------
    message
        Plain-English message the agent / user will see.
    hint
        Optional actionable hint (e.g. "increase ``duration``" or
        "check the input URL is reachable"). Concatenated to ``message``
        when present.
    status
        HTTP status the adapter should return. Defaults to 500. Set to 400
        for caller-fault errors (bad params, unreachable inputs); 502 for
        upstream-tool failures (ffmpeg crashed); leave default for
        anything else.
    """

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        status: int = 500,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.status = status

    def to_envelope(self) -> dict:
        """Render as the adapter's outbound error JSON."""
        text = self.message if not self.hint else f"{self.message}\n\nHint: {self.hint}"
        return {"error": text}
