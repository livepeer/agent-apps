"""Exercise the managed Daydream app against a local Songs API double."""

import asyncio
from collections import deque
import json
import os
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import daydream
import entry

TAKES = [
    {
        "n": 1,
        "mp3_url": "https://example.invalid/one.mp3",
        "wav_url": "https://example.invalid/one.wav",
        "stems_ready": True,
        "stems": {"drums": "https://example.invalid/drums.wav"},
        "waveform": [0.1],
    },
    {"n": 2, "mp3_url": "https://example.invalid/two.mp3"},
]


class DaydreamTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, responses, *, key="private-key", poll_s=0.002, stems_s=30, history=100000):
        replies = deque(responses)
        self.calls = []
        self.submitted = asyncio.Event()

        async def reply(request):
            self.calls.append((
                request.method, request.path, request.headers.get("Authorization"),
                await request.json() if request.method == "POST" else None,
            ))
            if request.method == "POST":
                self.submitted.set()
            response = replies.popleft() if len(replies) > 1 else replies[0]
            if isinstance(response, web.Response):
                return response
            return web.json_response(response, status=202 if request.method == "POST" else 200)

        provider = web.Application()
        provider.router.add_post("/v1/songs", reply)
        provider.router.add_get("/v1/songs/{id}", reply)
        host = await self.enterAsyncContext(TestServer(provider))
        self.enterContext(patch.dict(os.environ, {
            "BACKEND_KIND": "daydream",
            "LIVEPEER_RUNTIME_CAPACITY": "3",
            "LIVEPEER_RUNTIME_INSTANCE_ID": "backend",
            "LIVEPEER_RUNTIME_APPS": json.dumps([{"name": "storyboard/daydream-music", "path": "/apps/o0"}]),
            "DAYDREAM_API_URL": str(host.make_url("/v1")),
            "DAYDREAM_API_KEY": key,
            "DAYDREAM_TIMEOUT_S": "600",
            "LR_DAYDREAM_LEASE_S": "60",
            "LR_APP_SESSION_HISTORY_LIMIT": str(history),
        }))
        self.enterContext(patch.multiple(daydream, POLL_S=poll_s, STEMS_S=stems_s))
        app = entry.create_app()
        self.sessions = app[entry.SESSIONS_KEY]
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))

    async def call(self, method, endpoint, *, sid="one", route="r-backend-0", **kwargs):
        return await self.client.request(method, f"/apps/o0/{endpoint}", headers={
            "Livepeer-Session-Id": sid, "Livepeer-Runner-Route": route,
        }, **kwargs)

    async def result(self):
        await asyncio.wait_for(self.sessions.jobs["one"].execution, 2)
        return await self.call("GET", "result")

    async def test_replay_conflict_and_polling_results(self):
        await self.start([
            {"id": "song-1", "status": "queued", "position": 1},
            web.json_response({"error": "transient"}, status=503),
            web.Response(text="<html>Maintenance</html>", content_type="text/html"),
            web.Response(text="{", content_type="application/json"),
            {"id": "song-1", "status": "rendering"},
            {"id": "song-1", "status": "done", "takes": [{**TAKES[0], "stems_ready": False}]},
            {"id": "song-1", "status": "done", "takes": TAKES, "access_token": "private-key"},
        ])
        self.assertEqual((await self.client.get("/health")).status, 200)
        self.assertEqual((await self.call("POST", "generate", route="wrong", json={"prompt": "piano"})).status, 404)
        self.assertEqual((await self.client.post("/generate", json={"prompt": "piano"})).status, 404)
        self.assertFalse(self.sessions.jobs)

        payload = {"prompt": "piano", "duration": 10.0, "key": "F# minor", "variations": 2}
        first, replay = await asyncio.gather(
            self.call("POST", "generate", json={
                **payload, "prompt": " piano ", "duration": 10, "key": " f#  MINOR ",
                "lyrics_prompt": "[Instrumental]",
            }),
            self.call("POST", "generate", json=payload),
        )
        self.assertEqual((first.status, replay.status), (202, 202))
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "other"})).status, 409)
        response = await self.result()
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["url"], TAKES[0]["mp3_url"])
        self.assertEqual(body["metadata"]["daydream"]["takes"], [
            {name: value for name, value in TAKES[0].items() if name != "waveform"}, TAKES[1],
        ])
        self.assertNotIn("private-key", str(body))
        events = await self.call("GET", "events")
        self.assertIn("event: result-ready", await events.text())
        self.assertEqual(
            self.calls,
            [("POST", "/v1/songs", "Bearer private-key", payload)]
            + [("GET", "/v1/songs/song-1", "Bearer private-key", None)] * 6,
        )

    async def test_invalid_requests_do_not_submit(self):
        await self.start([])
        for payload in (
            [], {}, {"prompt": " "}, {"prompt": "x" * 401}, {"prompt": "x", "duration": 9},
            {"prompt": "x", "duration": 10 ** 400}, {"prompt": "x", "bpm": True},
            {"prompt": "x", "variations": 3}, {"prompt": "x", "seed": -1},
            {"prompt": "x", "loop": "true"}, {"prompt": "x", "key": "E# major"},
            {"prompt": "x", "lyrics": "vocals"}, {"prompt": "x", "instrumental": False},
            {"prompt": "x", "reference_audio_url": "https://example.invalid/reference.mp3"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual((await self.call("POST", "generate", json=payload)).status, 400)
        self.assertEqual((await self.call("POST", "generate", data="{")).status, 400)
        self.assertIsNone(self.sessions.jobs["one"].execution)
        self.assertFalse(self.calls)

    async def test_heartbeat_and_expiry(self):
        await self.start([{"id": "song-1", "status": "queued"}], poll_s=3600, history=1)
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 202)
        await asyncio.wait_for(self.submitted.wait(), 2)
        job = self.sessions.jobs["one"]
        deadline = job.deadline
        self.assertEqual((await self.call("GET", "status")).status, 200)
        self.assertEqual((await self.call("GET", "result")).status, 202)
        self.assertEqual(job.deadline, deadline)
        self.assertEqual((await self.call("POST", "heartbeat")).status, 200)
        self.assertGreater(job.deadline, deadline)
        self.assertEqual((await self.call("GET", "status", sid="two")).status, 200)

        job.deadline = asyncio.get_running_loop().time() - 1
        self.assertEqual((await self.call("GET", "result")).status, 410)
        self.assertTrue(job.execution.cancelled())
        self.assertEqual((await self.call("GET", "result")).status, 410)
        self.assertEqual((await self.call("POST", "heartbeat")).status, 410)
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 410)
        self.assertNotIn("one", self.sessions.jobs)
        self.assertEqual([call[0] for call in self.calls], ["POST"])

    async def test_missing_stems_preserve_the_mix(self):
        take = {**TAKES[0], "stems_ready": False}
        await self.start([{"id": "song-1", "status": "done", "takes": [take]}], stems_s=0.02)
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 202)
        response = await self.result()
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["url"], take["mp3_url"])
        self.assertTrue(body["metadata"]["daydream"]["warnings"])
        self.assertEqual(sum(call[0] == "POST" for call in self.calls), 1)

    async def test_terminal_errors_never_retry_a_submission(self):
        for status in (307, 429, 503):
            with self.subTest(status=status):
                await self.start([web.json_response(
                    {"error": "private-key"}, status=status, headers={"Location": "/v1/songs"},
                )])
                for _ in range(2):
                    self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 202)
                response = await self.result()
                self.assertEqual(response.status, 502)
                body = await response.json()
                self.assertEqual(body["provider_status"], status)
                self.assertIn("daydream_generation_failed", body["error"])
                self.assertEqual("daydream_submission_refused" in body["error"], status == 429)
                self.assertNotIn("private-key", str(body))
                self.assertEqual([call[0] for call in self.calls], ["POST"])

    async def test_missing_api_key(self):
        await self.start([], key=" ")
        health = await self.client.get("/health")
        self.assertEqual(health.status, 503)
        self.assertEqual(await health.json(), {"status": "unconfigured"})
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 503)
        self.assertFalse(self.calls)
