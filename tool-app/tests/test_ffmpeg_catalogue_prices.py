"""Check the FFmpeg catalog bundled by default in managed builds."""

import json
from pathlib import Path
import subprocess
import sys

TOOL_APP = Path(__file__).resolve().parents[1]


def test_managed_tools_use_priced_catalog(tmp_path):
    context = tmp_path / "context"
    subprocess.run([
        sys.executable, str(TOOL_APP.parent / "runtime-app/prepare.py"),
        "--output", str(context),
    ], check=True)
    bundled = (context / "tools.json").read_bytes()
    assert bundled == (TOOL_APP / "capabilities.ffmpeg.json").read_bytes()
    tools = json.loads(bundled)
    names = {tool["name"] for tool in tools}
    assert len(names) == len(tools)
    assert {"ffmpeg-masked-composite", "ffmpeg-retime"} <= names
    for tool in tools:
        assert tool.pop("price_usd") > 0
    assert tools == json.loads((TOOL_APP / "capabilities.example.json").read_text())
