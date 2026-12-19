"""Run a managed FFmpeg job in its own process group."""
import json
import os

from livepeer_tool_adapter.jobs import MAX_MANAGED_ARTIFACT_BYTES
from livepeer_tool_ffmpeg.supervise import run


async def execute_process(worker_path, timeout, cap, params, work_dir, auth, record_failure):
    # Each job gets a fresh process group and only the environment needed by FFmpeg.
    allowed = ("PATH", "PYTHONPATH", "LANG", "LIVEPEER_TOOL_SCRATCH_SLOTS")
    child_env = {key: os.environ[key] for key in allowed if key in os.environ}
    child_env.update(HOME="/tmp", TMPDIR="/tmp")
    child_env["LIVEPEER_TOOL_MAX_ARTIFACT_BYTES"] = str(MAX_MANAGED_ARTIFACT_BYTES)
    payload = {"capability": cap.name, "params": params, "work_dir": str(work_dir)}
    if cap.name in {"ffmpeg-masked-composite", "ffmpeg-retime"}:
        timeout = int(os.environ.get("REGIONAL_BACKEND_TIMEOUT", timeout))
    code, output = await run(
        ["python", str(worker_path)], json.dumps(payload).encode(), timeout, child_env,
    )
    record_failure("worker_exit" if code else "invalid_worker_output", code or None)
    if code or len(output) > 1048576:
        return 500, {"error": "tool job failed"}
    result = json.loads(output)
    if "error" in result:
        status = result.get("status", 400)
        if type(status) is int and 400 <= status <= 599:
            record_failure("worker_timeout" if result.get("timed_out") is True else "tool_error")
        return status, {"error": result["error"]}
    return 200, result
