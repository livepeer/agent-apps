"""Shared HTTP fixtures for the FFmpeg worker."""
import json
import sys

import pytest
from fastapi.testclient import TestClient

from livepeer_tool_ffmpeg import server


@pytest.fixture
def client():
    with TestClient(server.app) as test_client:
        yield test_client


@pytest.fixture
def local_worker(monkeypatch):
    def configure(inputs):
        program = """
import json
import sys
from pathlib import Path
from livepeer_tool_ffmpeg.worker import main
from livepeer_tool_sdk import sdk

inputs = json.loads(sys.argv[1])
sdk.fetch_inputs = lambda urls, work_dir: [Path(inputs[url]) for url in urls]
main()
"""
        media = json.dumps({url: str(path) for url, path in inputs.items()})
        monkeypatch.setattr(server, "_WORKER", [sys.executable, "-c", program, media])

    return configure
