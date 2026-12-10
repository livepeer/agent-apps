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
            "LIVEPEER_RUNTIME_APPS": json.dumps([{"name": "daydream/music", "path": "/apps/o0"}]),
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

    async def generate(self, payload, status=202, **kwargs):
        response = await self.call("POST", "generate", json=payload, **kwargs)
        self.assertEqual(response.status, status)

    async def result(self):
        await asyncio.wait_for(self.sessions.jobs["one"].execution, 2)
        return await self.call("GET", "result")

    async def test_replay_conflict_and_polling_results(self):
        await self.start([
            {"id": "song-1", "status": "queued", "position": 1},
            web.json_response({"error": "transient"}, status=503),
            web.Response(text="<html>Maintenance</html>", content_type="text/html"),
            web.Response(text="{", content_type="application/json"),
            {},
            [],
            {"id": "song-1", "status": "rendering"},
            {"id": "song-1", "status": "done", "takes": []},
            {"id": "song-1", "status": "done", "takes": [None, TAKES[1]]},
            {"id": "song-1", "status": "done", "takes": [{"mp3_url": " "}]},
            {"id": "song-1", "status": "done", "takes": [{"mp3_url": "https://cdn%zz.example.invalid/mix.mp3"}]},
            {"id": "song-1", "status": "done", "takes": [{**TAKES[0], "stems_ready": False}]},
            {"id": "song-1", "status": "done", "takes": TAKES, "access_token": "private-key"},
        ])
        self.assertEqual((await self.client.get("/health")).status, 200)
        await self.generate({"prompt": "piano"}, 404, route="wrong")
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
        await self.generate({"prompt": "other"}, 409)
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
            + [("GET", "/v1/songs/song-1", "Bearer private-key", None)] * 12,
        )

    async def test_invalid_requests_do_not_submit(self):
        await self.start([{"id": "song-1", "status": "done", "takes": TAKES}])
        picture = {"download_url": "https://example.invalid/cover.png"}
        cue = {"caption": "warm strings"}
        for payload in (
            [], {}, {"prompt": " "}, {"prompt": "x" * 401}, {"prompt": "x", "duration": 9},
            {"prompt": "x", "duration": 10 ** 400}, {"prompt": "x", "bpm": True},
            {"prompt": "x", "variations": 3}, {"prompt": "x", "seed": -1},
            {"prompt": "x", "loop": "true"}, {"prompt": "x", "key": "E# major"},
            {"prompt": "x", "lyrics": "vocals"}, {"prompt": "x", "instrumental": False},
            {"prompt": "x", "reference_audio_url": "https://example.invalid/reference.mp3"},
            {"picture": "http://example.invalid/cover.png"}, {"picture": {}},
            {"picture": "https://user@example.invalid/cover.png"}, {"picture": picture, "image_url": picture["download_url"]},
            {"picture": "https://example.invalid:bad/cover.png"}, {"image_url": picture},
            {"picture": "https://cdn%zz.example.invalid/cover.png"},
            {"picture": picture, "cue": cue, "duration": 20}, {"cue": cue},
            {"cue": {}, "duration": 20}, {"cue": cue, "duration": 1},
            {"cue": {**cue, "accents": "a click"}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 21, "sound": "click"}]}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 2, "end": 2.25, "sound": "click"}]}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 0, "end": 0.4996, "sound": "click"}]}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 1e-30, "end": 0.5, "sound": "click"}]}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 2, "end": 32.001, "sound": "click"}]}, "duration": 60},
            {"cue": {**cue, "accents": [{"at": 2, "sound": "click", "shape": "fade"}]}, "duration": 20},
            {"cue": {**cue, "accents": [{"at": 0, "end": n, "sound": "rain"} for n in range(1, 14)]}, "duration": 20},
            {"cue": {**cue, "sections": [None]}, "duration": 20},
            {"cue": {**cue, "sections": [{"start": 0, "end": 0.9}]}, "duration": 20},
            {"cue": {**cue, "sections": [{"start": 1e-30, "end": 1}]}, "duration": 20},
            {"cue": {**cue, "sections": [{"start": 0, "end": 2, "energy": 1},
                                        {"start": 2, "end": 4, "energy": 4}]}, "duration": 20},
            {"cue": {**cue, "sections": [{"start": 0, "end": 2, "parts": {"drums": "maybe"}}]}, "duration": 20},
            {"cue": {**cue, "sections": [{"start": 0, "end": 2, "energy": True}]}, "duration": 20},
            {"cue": {**cue, "hits": [{"at": 1, "strength": "hard"}] * 3}, "duration": 20},
            {"cue": {**cue, "voice": [[4, 2]]}, "duration": 20},
            {"cue": {**cue, "bpm_low": 90, "bpm_high": 95}, "duration": 20},
            {"cue": {**cue, "bpm_low": 88.5}, "duration": 20},
            {"cue": {**cue, "ending": "loop"}, "duration": 20},
            {"cue": cue, "video": {"url": "https://example.invalid/clip.mp4", "key": "upload"}},
            {"cue": cue, "video": {"url": "https://example.invalid:bad/clip.mp4"}},
            {"prompt": "x", "video": {"url": "https://example.invalid/clip.mp4"}},
        ):
            with self.subTest(payload=payload):
                await self.generate(payload, 400)
        self.assertEqual((await self.call("POST", "generate", data="{")).status, 400)
        self.assertIsNone(self.sessions.jobs["one"].execution)
        self.assertFalse(self.calls)
        corrected = {
            "cue": {**cue, "accents": [{"at": 4.02, "end": 34.02, "sound": "rain"}]},
            "duration": 4.02,
        }
        await self.generate(corrected)
        self.assertEqual((await self.result()).status, 200)

    async def test_picture_can_replace_the_prompt(self):
        image = "https://example.invalid/scene.webp?token=example"
        inputs = {"picture": True}
        await self.start([{"id": "song-1", "status": "done", "takes": TAKES, "inputs": inputs}])
        for fields in (
            {"picture": {"download_url": image}}, {"picture": image}, {"image_url": image},
        ):
            await self.generate({**fields, "duration": 2, "bpm": 40})
        await self.generate({"image_url": "https://example.invalid/other.png"}, 409)
        response = await self.result()
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["metadata"]["daydream"]["inputs"], inputs)
        self.assertEqual(self.calls, [("POST", "/v1/songs", "Bearer private-key", {
            "picture": {"download_url": image}, "duration": 2.0, "bpm": 40,
        })])

        await self.generate({"picture": image, "prompt": " warm strings "}, sid="guided")
        await asyncio.wait_for(self.sessions.jobs["guided"].execution, 2)
        self.assertEqual(self.calls[-1][3], {"picture": {"download_url": image}, "prompt": "warm strings"})

    async def test_cue_sheet_returns_the_mix_and_separate_sounds(self):
        cue = {
            "caption": "warm strings",
            "accents": [
                {"at": 0, "sound": "wind"},
                {"at": 0.07, "end": 0.57, "sound": "click"},
                {"at": 1.5, "end": 31.5, "sound": "rain", "level": "soft", "shape": "swell"},
            ],
            "sections": [{"start": 0, "end": 5, "parts": {"drums": "off"}, "energy": 2, "words": "quiet start"}],
            "hits": [{"at": 0, "strength": "hard"}], "voice": [[0, 1]],
            "bpm_low": 88, "bpm_high": 104,
        }
        rendered = {**cue, "sections": [{**cue["sections"][0], "end": 4.8}]}
        equivalent_cue = {
            **cue,
            "accents": [{**cue["accents"][0], "at": -0.0, "level": "normal", "shape": "hit"}, *cue["accents"][1:]],
            "sections": [{**cue["sections"][0], "start": -0.0, "end": 5.0, "energy": 2.0, "extra": 1}],
            "hits": [{"at": -0.0, "strength": "hard", "extra": 1}], "voice": [[-0.0, 1.0]],
            "bpm_low": 88.0, "bpm_high": 104.0, "key": None, "ending": "button",
        }
        sound = {"sound": "rain", "seconds": 1.5, "wav_url": "https://example.invalid/rain.wav"}
        video_url = "https://example.invalid/clip.mp4"
        for attachment in (
            {"duration": 40},
            {"video": {"url": video_url}},
            {"video": {"key": "gen/uploads/clip.mp4"}},
        ):
            with self.subTest(attachment=attachment):
                take = {**TAKES[0], "sounds_url": "https://example.invalid/sounds.flac"}
                response_cue = {"cue": rendered}
                if "video" in attachment:
                    response_cue = {"video": {"cue": rendered, "input": "private-input"}}
                    take["video_url"] = "https://example.invalid/scored.mp4"
                await self.start([
                    {"id": "song-1", "status": "queued"},
                    {"id": "song-1", "status": "done", "takes": [take], **response_cue,
                     "sounds": [{**sound, "access_token": "private-key"}], "sounds_missing": ["wind"]},
                ])
                await self.generate({**attachment, "cue": equivalent_cue, "variations": 2.0})
                await self.generate({**attachment, "cue": cue, "variations": 2})
                changed = {**attachment, "cue": {**cue, "ending": "fade"}, "variations": 2}
                await self.generate(changed, 409)
                response = await self.result()
                self.assertEqual(response.status, 200)
                body = await response.json()
                metadata = body["metadata"]["daydream"]
                self.assertEqual(body["url"], take["mp3_url"])
                self.assertEqual(metadata["takes"][0]["sounds_url"], take["sounds_url"])
                if "video" in attachment:
                    self.assertEqual(metadata["video"], {"cue": rendered})
                    self.assertEqual(metadata["takes"][0]["video_url"], take["video_url"])
                else:
                    self.assertEqual(metadata["cue"], rendered)
                self.assertEqual(metadata["sounds_missing"], ["wind"])
                self.assertEqual(metadata["sounds"], [sound])
                self.assertEqual(self.calls, [
                    ("POST", "/v1/songs", "Bearer private-key", {**attachment, "cue": cue, "variations": 2}),
                    ("GET", "/v1/songs/song-1", "Bearer private-key", None),
                ])
                sent = self.calls[0][3]
                self.assertIs(type(sent["cue"]["sections"][0]["energy"]), int)
                self.assertIs(type(sent["cue"]["bpm_low"]), int)
                self.assertIs(type(sent["variations"]), int)

    async def test_heartbeat_and_expiry(self):
        await self.start([{"id": "song-1", "status": "queued"}], poll_s=3600, history=1)
        await self.generate({"prompt": "x"})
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
        await self.generate({"prompt": "x"}, 410)
        self.assertNotIn("one", self.sessions.jobs)
        idle = self.sessions.jobs["two"]
        idle.deadline = asyncio.get_running_loop().time() - 1
        self.assertEqual((await self.call("GET", "status", sid="two")).status, 410)
        self.assertEqual((await self.call("GET", "status", sid="three")).status, 200)
        await self.generate({"prompt": "x"}, 410, sid="two")
        self.assertEqual([call[0] for call in self.calls], ["POST"])

    async def test_missing_stems_preserve_the_mix(self):
        take = {**TAKES[0], "stems_ready": False}
        await self.start([{"id": "song-1", "status": "done", "takes": [take]}], stems_s=0.02)
        await self.generate({"prompt": "x"})
        response = await self.result()
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["url"], take["mp3_url"])
        self.assertTrue(body["metadata"]["daydream"]["warnings"])
        self.assertEqual(sum(call[0] == "POST" for call in self.calls), 1)

    async def test_terminal_errors_never_retry_a_submission(self):
        for status in (307, 403, 429, 503):
            with self.subTest(status=status):
                await self.start([web.json_response(
                    {"error": "private-key"}, status=status, headers={"Location": "/v1/songs"},
                )])
                for _ in range(2):
                    await self.generate({"prompt": "x"})
                response = await self.result()
                self.assertEqual(response.status, 502)
                body = await response.json()
                self.assertEqual(body["provider_status"], status)
                self.assertIn("daydream_generation_failed", body["error"])
                self.assertEqual("daydream_submission_refused" in body["error"], status in (403, 429))
                self.assertNotIn("private-key", str(body))
                self.assertEqual([call[0] for call in self.calls], ["POST"])

    async def test_missing_api_key(self):
        await self.start([], key=" ")
        health = await self.client.get("/health")
        self.assertEqual(health.status, 503)
        self.assertEqual(await health.json(), {"status": "unconfigured"})
        await self.generate({"prompt": "x"}, 503)
        self.assertFalse(self.calls)
