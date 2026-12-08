"""Run only the curated tool registry; parent owns process-group lifetime."""
import json
import sys
from subprocess import TimeoutExpired
from livepeer_tool_ffmpeg import tool_app
from livepeer_tool_sdk.errors import ToolError
request = json.load(sys.stdin)
try:
    result = tool_app.handle(request.pop("capability"), dict(request, auth={}))
except ToolError as error:
    result = {"error": str(error), "status": error.status, "timed_out": isinstance(error.__cause__, TimeoutExpired)}
json.dump(result, sys.stdout)
