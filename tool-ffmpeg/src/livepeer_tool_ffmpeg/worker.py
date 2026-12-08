"""Run one /run request. The HTTP server owns the process group."""
import json
import logging
import os
import signal
import sys

from livepeer_tool_sdk.errors import ToolError

from . import tool_app

logger = logging.getLogger(__name__)


def _terminate(_signum, _frame):
    # Let downloads unwind and discard partial cache files on cancellation.
    raise SystemExit(1)


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "info").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    signal.signal(signal.SIGTERM, _terminate)
    capability, body = json.load(sys.stdin)
    try:
        status, result = 200, tool_app.handle(capability, body)
    except ToolError as exc:
        status, result = exc.status, exc.to_envelope()
    except Exception as exc:
        logger.exception("unhandled error in /run/%s", capability)
        status, result = 500, {"error": f"unhandled tool error: {exc}"}
    json.dump([status, result], sys.stdout)


if __name__ == "__main__":
    main()
