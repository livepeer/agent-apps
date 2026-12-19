"""Exercise the managed Daydream app against a local Songs API double."""

import asyncio
from hashlib import sha256
from collections import deque
import os
from pathlib import Path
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
        "stem_waveforms": {"drums": [0.1]},
        "sounds_waveform": [0.1],
    },
]


def app_job_id(name):
    return sha256(name.encode()).hexdigest()


def app_job_key(name):
    return sha256(bytes.fromhex(app_job_id(name))).digest()


class DaydreamTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, responses, *, kind="daydream-livepeer", key="private-key", poll_s=0.002,
                    collection_timeout=600, history=100000, request_timeout=30):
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
            if callable(response):
                return await response(request)
            if isinstance(response, web.Response):
                return response
            return web.json_response(response, status=202 if request.method == "POST" else 200)

        provider = web.Application()
        provider.router.add_post("/v1/songs", reply)
        provider.router.add_get("/v1/songs/{id}", reply)
        provider.router.add_post("/v1/songs/{id}/{n}/edit", reply)
        provider.router.add_post("/v1/plan", reply)
        provider.router.add_post("/v1/uploads", reply)
        host = await self.enterAsyncContext(TestServer(provider))
        self.enterContext(patch.dict(os.environ, {
            "BACKEND_KIND": kind,
            "DAYDREAM_API_URL": str(host.make_url("/v1")),
            "DAYDREAM_API_KEY": key,
            "DAYDREAM_TIMEOUT_S": str(collection_timeout),
            "LR_DAYDREAM_LEASE_S": "60",
            "LR_APP_SESSION_HISTORY_LIMIT": str(history),
        }))
        self.enterContext(patch.object(entry, "HERE", Path(os.environ.get("RUNTIME_APP_TEST_CONTEXT", "/app"))))
        self.enterContext(patch.multiple(daydream, POLL_S=poll_s, REQUEST_TIMEOUT_S=request_timeout))
        app = entry.create_app()
        self.sessions = app[entry.SESSIONS_KEY]
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))

    async def call(self, method, endpoint, *, sid="one", route="daydream-route", headers=None, **kwargs):
        return await self.client.request(method, f"/apps/o0/{endpoint}", headers={
            "App-Job-Id": app_job_id(sid), "Livepeer-Runner-Route": route, **(headers or {}),
        }, **kwargs)

    async def generate(self, payload, status=202, **kwargs):
        response = await self.call("POST", "generate", json=payload, **kwargs)
        self.assertEqual(response.status, status)

    async def result(self):
        await asyncio.wait_for(self.sessions.jobs[app_job_key("one")].execution, 2)
        return await self.call("GET", "result")

    async def post(self, endpoint, payload, *, sid="one", status=200):
        response = await self.call("POST", endpoint, sid=sid, json=payload)
        self.assertEqual(response.status, status)
        return response

    async def test_preparation_limits_are_per_reservation(self):
        async def prepare(request):
            if request.path == "/v1/plan":
                return web.json_response({"plan_id": "provider-plan"})
            return web.json_response({
                "key": "provider-upload", "upload_url": "https://example.invalid/audio", "expires_in": 90,
            })

        for kind in ("daydream", "daydream-livepeer"):
            with self.subTest(kind=kind):
                await self.start([prepare], kind=kind)
                for endpoint, payload, limit in (
                    ("v1/plan", {"prompt": "strings"}, 4),
                    ("v1/uploads", {"type": "audio/wav", "bytes": 128}, 10),
                ):
                    for _ in range(limit):
                        await self.post(endpoint, payload)
                    calls = len(self.calls)
                    await self.post(endpoint, payload, status=429)
                    self.assertEqual(len(self.calls), calls)
                    await self.post(endpoint, payload, sid="two")
                    self.assertEqual(len(self.calls), calls + 1)

    async def test_plan_and_upload_handles_are_reservation_scoped(self):
        for kind, submit in (("daydream", "v1/songs"), ("daydream-livepeer", "generate")):
            with self.subTest(kind=kind):
                audio = {"key": "provider-audio", "upload_url": "https://example.invalid/audio", "expires_in": 90}
                video = {"key": "provider-video", "upload_url": "https://example.invalid/video", "expires_in": 90}
                song = {"id": "song-1", "status": "done", "takes": TAKES}
                await self.start([
                    web.json_response(audio), web.json_response(video),
                    web.json_response({"plan_id": "provider-plan", "planned": True}), song, song,
                ], kind=kind)
                heartbeat = await self.call("POST", "heartbeat")
                self.assertEqual(heartbeat.status, 204 if kind == "daydream" else 200)
                response = await self.post("v1/uploads", {"type": "audio/wav", "bytes": 128})
                upload = await response.json()
                self.assertEqual(upload["upload_url"], audio["upload_url"])
                self.assertEqual(upload["audio"], {"key": audio["key"]})
                response = await self.post("v1/uploads", {"type": "video/mp4", "bytes": 2048}, sid="two")
                video_key = (await response.json())["video"]
                for sid, key in (("two", audio["key"]), ("one", "unregistered"), ("two", video_key["key"])):
                    await self.post("v1/plan", {"prompt": "strings", "reference": {"key": key}}, sid=sid, status=400)
                response = await self.post("v1/plan", {"prompt": "strings", "reference": upload["audio"]})
                plan = {"plan_id": (await response.json())["plan_id"]}
                await self.post(submit, plan, sid="two", status=400)
                await self.post(submit, {**plan, "seed": 3}, status=202)
                await self.post("v1/plan", {"prompt": "new"}, status=409)
                await self.post(submit, {"cue": {"caption": "music"}, "video": video_key}, sid="two", status=202)
                for sid in ("one", "two"):
                    await self.sessions.jobs[app_job_key(sid)].execution
                self.assertEqual([(path, body) for _method, path, _auth, body in self.calls], [
                    ("/v1/uploads", {"type": "audio/wav", "bytes": 128}),
                    ("/v1/uploads", {"type": "video/mp4", "bytes": 2048}),
                    ("/v1/plan", {"prompt": "strings", "reference": {"key": "provider-audio"}}),
                    ("/v1/songs", {"plan_id": "provider-plan", "seed": 3, "variations": 1}),
                    ("/v1/songs", {"cue": {"caption": "music"}, "video": {"key": "provider-video"}, "variations": 1}),
                ])

    async def test_edit_grant_requires_a_new_reservation_and_authorizes_only_its_source(self):
        for kind, submit in (("daydream", "v1/songs"), ("daydream-livepeer", "generate")):
            with self.subTest(kind=kind):
                source = {"id": "source", "status": "done", "takes": TAKES}
                edited = {"id": "edit", "status": "done", "takes": TAKES, "edited": {"id": "source", "n": 1}}
                audio = {"key": "provider-key", "upload_url": "https://example.invalid/audio", "expires_in": 100}
                await self.start([source, web.json_response(audio), edited], kind=kind)
                edit_path = "v1/songs/source/1/edit"
                await self.post(edit_path, {"edit_token": "unknown"}, status=404)
                initial = await self.post(submit, {"prompt": "strings"}, status=202)
                if kind == "daydream":
                    token = (await initial.json())["edit_token"]
                else:
                    result = await self.result()
                    self.assertEqual(result.headers["Cache-Control"], "no-store")
                    token = (await result.json())["metadata"]["daydream"]["edit_token"]
                edit = {"edit_token": token, "keep": ["drums", "bass"]}
                await self.post("v1/songs/other/1/edit", edit, sid="two", status=404)
                expired_at = daydream.time.time() + daydream.EDIT_TOKEN_TTL + 1
                with patch.object(daydream.time, "time", return_value=expired_at):
                    await self.post(edit_path, edit, sid="two", status=404)
                await self.post(edit_path, edit, status=409)
                await self.sessions.release(app_job_key("one"))
                upload = await self.post("v1/uploads", {"type": "audio/wav", "bytes": 128}, sid="two")
                edit["parts"] = {"keys": {"audio": (await upload.json())["audio"]}}
                await self.post(edit_path, edit, sid="three", status=400)
                for _ in range(2):
                    response = await self.post(edit_path, edit, sid="two", status=202)
                await self.sessions.jobs[app_job_key("two")].execution
                if kind == "daydream":
                    self.assertEqual((await response.json())["id"], "edit")
                else:
                    result = await self.call("GET", "result", sid="two")
                    self.assertEqual((await result.json())["metadata"]["daydream"]["id"], "edit")
                edits = [call for call in self.calls if call[1].endswith("/edit")]
                self.assertEqual(edits, [("POST", "/v1/songs/source/1/edit", "Bearer private-key", {
                    "keep": ["drums", "bass"], "parts": {"keys": {"audio": {"key": "provider-key"}}},
                })])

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
            {"id": "song-1", "status": "done", "takes": [None, TAKES[0]]},
            {"id": "song-1", "status": "done", "takes": [{"mp3_url": " "}]},
            {"id": "song-1", "status": "done", "takes": [{"mp3_url": "https://cdn%zz.example.invalid/mix.mp3"}]},
            {"id": "song-1", "status": "done", "takes": [{**TAKES[0], "stems_ready": False}]},
            {"id": "song-1", "status": "done", "takes": TAKES, "access_token": "private-key"},
        ])
        self.assertEqual((await self.client.get("/health")).status, 200)
        await self.generate({"prompt": "piano"}, 404, route="")
        self.assertEqual((await self.client.post("/generate", json={"prompt": "piano"})).status, 404)
        self.assertFalse(self.sessions.jobs)

        payload = {"prompt": "piano", "duration": 10.0, "key": "F# minor"}
        first, replay = await asyncio.gather(
            self.call("POST", "generate", json={
                **payload, "prompt": " piano ", "duration": 10, "key": " f#  MINOR ",
                "lyrics_prompt": "[Instrumental]", "variations": 1,
            }),
            self.call("POST", "generate", json=payload),
        )
        self.assertEqual((first.status, replay.status), (202, 202))
        await self.generate({"prompt": "other"}, 409)
        response = await self.result()
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["url"], TAKES[0]["mp3_url"])
        self.assertEqual(body["metadata"]["daydream"]["takes"], TAKES)
        self.assertNotIn("private-key", str(body))
        events = await self.call("GET", "events")
        self.assertIn("event: result-ready", await events.text())
        self.assertEqual(
            self.calls,
            [("POST", "/v1/songs", "Bearer private-key", {**payload, "variations": 1})]
            + [("GET", "/v1/songs/song-1", "Bearer private-key", None)] * 12,
        )

    async def test_invalid_requests_do_not_submit(self):
        await self.start([{"id": "song-1", "status": "done", "takes": TAKES}])
        picture = {"download_url": "https://example.invalid/cover.png"}
        cue = {"caption": "warm strings"}
        for payload in (
            [], {}, {"prompt": " "}, {"prompt": "x" * 401}, {"prompt": "x", "duration": 1},
            {"prompt": "x", "duration": 10 ** 400}, {"prompt": "x", "bpm": True},
            {"prompt": "x", "variations": 2}, {"prompt": "x", "seed": -1},
            {"prompt": "x", "loop": "true"}, {"prompt": "x", "key": "E# major"},
            {"prompt": "x", "lyrics": "vocals"}, {"prompt": "x", "instrumental": False},
            {"prompt": "x", "reference_audio_url": "https://example.invalid/reference.mp3"},
            {"picture": "http://example.invalid/cover.png"}, {"picture": {}},
            {"picture": "https://user@example.invalid/cover.png"}, {"picture": picture, "image_url": picture["download_url"]},
            {"picture": "https://example.invalid:bad/cover.png"}, {"image_url": 42},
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
        self.assertIsNone(self.sessions.jobs[app_job_key("one")].execution)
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
            {"image_url": {"download_url": image}},
        ):
            await self.generate({**fields, "duration": 2, "bpm": 40})
        await self.generate({"image_url": "https://example.invalid/other.png"}, 409)
        response = await self.result()
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["metadata"]["daydream"]["inputs"], inputs)
        self.assertEqual(self.calls, [("POST", "/v1/songs", "Bearer private-key", {
            "picture": {"download_url": image}, "duration": 2.0, "bpm": 40, "variations": 1,
        })])

        await self.generate({"picture": image, "prompt": " warm strings "}, sid="guided")
        await asyncio.wait_for(self.sessions.jobs[app_job_key("guided")].execution, 2)
        self.assertEqual(self.calls[-1][3], {"picture": {"download_url": image}, "prompt": "warm strings", "variations": 1})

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
                await self.generate({**attachment, "cue": equivalent_cue, "variations": 1.0})
                await self.generate({**attachment, "cue": cue})
                changed = {**attachment, "cue": {**cue, "ending": "fade"}}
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
                    ("POST", "/v1/songs", "Bearer private-key", {**attachment, "cue": cue, "variations": 1}),
                    ("GET", "/v1/songs/song-1", "Bearer private-key", None),
                ])
                sent = self.calls[0][3]
                self.assertIs(type(sent["cue"]["sections"][0]["energy"]), int)
                self.assertIs(type(sent["cue"]["bpm_low"]), int)

    async def test_heartbeat_and_expiry(self):
        await self.start([{"id": "song-1", "status": "queued"}], poll_s=3600, history=1)
        await self.generate({"prompt": "x"})
        await asyncio.wait_for(self.submitted.wait(), 2)
        job = self.sessions.jobs[app_job_key("one")]
        deadline = job.deadline
        self.assertEqual((await self.call("GET", "status")).status, 200)
        self.assertEqual((await self.call("GET", "result")).status, 202)
        self.assertEqual(job.deadline, deadline)
        self.assertEqual((await self.call("POST", "heartbeat")).status, 200)
        self.assertGreater(job.deadline, deadline)

        job.deadline = asyncio.get_running_loop().time() - 1
        self.assertEqual((await self.call("GET", "result")).status, 410)
        self.assertTrue(job.execution.cancelled())
        self.assertEqual((await self.call("GET", "result")).status, 410)
        self.assertEqual((await self.call("POST", "heartbeat")).status, 410)
        await self.generate({"prompt": "x"}, 410)
        self.assertNotIn(app_job_key("one"), self.sessions.jobs)
        self.assertEqual([call[0] for call in self.calls], ["POST"])

        self.assertEqual((await self.call("GET", "status", sid="two")).status, 200)
        self.submitted.clear()
        await self.generate({"prompt": "x"})
        await asyncio.wait_for(self.submitted.wait(), 2)
        self.assertEqual([call[0] for call in self.calls], ["POST", "POST"])

    async def test_missing_stems_preserve_the_mix(self):
        take = {**TAKES[0], "stems_ready": False}
        await self.start([{"id": "song-1", "status": "done", "takes": [take]}], collection_timeout=0.05)
        await self.generate({"prompt": "x"})
        response = await self.result()
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["url"], take["mp3_url"])
        self.assertTrue(body["metadata"]["daydream"]["warnings"])
        progress = (await (await self.call("GET", "status")).json())["progress"]
        self.assertEqual(progress["takes"], [take])
        self.assertEqual(sum(call[0] == "POST" for call in self.calls), 1)

    async def test_terminal_errors_never_retry_a_submission(self):
        cases = [
            web.json_response({"error": "private-key"}, status=307, headers={"Location": "/v1/songs"}),
            web.json_response({"error": "private-key"}, status=403),
            web.json_response({"detail": "forbidden"}, status=403),
            web.Response(text="limited", status=429),
            web.json_response({"error": "daydream_upstream_failure", "upstream_status": 429}, status=503),
        ]
        for upstream in cases:
            status = upstream.status
            with self.subTest(status=status, body=upstream.body):
                await self.start([upstream])
                for _ in range(2):
                    await self.generate({"prompt": "x"})
                response = await self.result()
                self.assertEqual(response.status, 503)
                body = await response.json()
                if status == 307:
                    self.assertEqual(body["upstream_status"], status)
                    self.assertEqual(body["upstream_error"], "daydream_upstream_failure")
                else:
                    self.assertEqual(body["provider_status"], status)
                self.assertIn("daydream_generation_failed", body["error"])
                self.assertEqual("daydream_submission_refused" in body["error"], status in (403, 429))
                if status in (403, 429):
                    self.assertNotIn("may have been accepted", body.get("message", ""))
                self.assertNotIn("private-key", str(body))
                self.assertEqual([call[0] for call in self.calls], ["POST"])

    async def test_missing_or_malformed_api_key(self):
        for kind, endpoint in (("daydream", "v1/songs"), ("daydream-livepeer", "generate")):
            for key in (" ", "Bearer key", "key\nkey", "key\x7f", "kéy"):
                with self.subTest(kind=kind, key=key):
                    await self.start([], kind=kind, key=key)
                    health = await self.client.get("/health")
                    self.assertEqual(health.status, 503)
                    self.assertEqual(await health.json(), {"status": "unconfigured"})
                    response = await self.call("POST", endpoint, json={"prompt": "x"})
                    self.assertEqual(response.status, 503)
                    self.assertEqual((await response.json())["error"], "daydream_unconfigured")
                    self.assertFalse(self.calls)

    async def test_both_offerings_accept_the_same_inputs_and_expose_the_same_media(self):
        preview = [{"mp3_url": "https://example.invalid/part.mp3", "waveform": [0.1]}]
        queued = {"id": "song-1", "status": "queued"}
        rendering = {**queued, "status": "rendering", "parts": preview, "playable": preview}
        cue = {"caption": "warm strings", "accents": [{"at": 0, "sound": f"sound {i % 12}"} for i in range(60)]}
        video = {"url": "https://example.invalid/clip.mp4"}
        result = {**queued, "status": "done", "takes": [{
            **TAKES[0], "video_url": "https://example.invalid/scored.mp4", "sounds_url": "https://example.invalid/sounds.flac",
        }], "video": {"cue": cue}, "sounds": [{"sound": "wind", "seconds": 1, "wav_url": "https://example.invalid/wind.wav"}]}
        reference = "https://example.invalid/reference.mp3"
        payload = {"cue": cue, "video": video, "reference": reference, "chords": "| Am | F | C | G |"}
        for kind, endpoint in (("daydream", "v1/songs"), ("daydream-livepeer", "generate")):
            with self.subTest(kind=kind):
                finish = asyncio.Event()

                async def finish_song(_request):
                    await finish.wait()
                    return web.json_response({**result, "sounds": [{**result["sounds"][0], "access_token": "scoped"}]})

                await self.start([queued, rendering, finish_song], kind=kind)
                for unsupported in ({"variations": 2}, {"like": "song-2"}, {"plan_id": "plan-1"},
                                    {"score": {"sound": "both"}}, {"video": {"key": "upload"}}):
                    self.assertEqual((await self.call("POST", endpoint, json={**payload, **unsupported})).status, 400)
                self.assertFalse(self.calls)
                submitted = await self.call("POST", endpoint, json=payload)
                self.assertEqual(submitted.status, 202)
                if kind == "daydream":
                    self.assertEqual(await submitted.json(), queued)
                    progress = await (await self.call("GET", "v1/songs/song-1")).json()
                    finish.set()
                    song = await (await self.call("GET", "v1/songs/song-1")).json()
                else:
                    try:
                        async with asyncio.timeout(2):
                            while True:
                                progress = (await (await self.call("GET", "status")).json()).get("progress", {})
                                if progress.get("status") == "rendering":
                                    break
                                await asyncio.sleep(0.002)
                    finally:
                        finish.set()
                    song = (await (await self.result()).json())["metadata"]["daydream"]
                self.assertEqual(progress["parts"], preview)
                self.assertEqual(progress["playable"], preview)
                song.pop("edit_token", None)
                self.assertEqual(song, result)
                self.assertEqual(self.calls[0], ("POST", "/v1/songs", "Bearer private-key", {
                    **payload, "reference": {"download_url": reference}, "variations": 1,
                }))

    async def test_native_replay_ownership_and_lease(self):
        queued = {"id": "song-1", "status": "queued"}
        await self.start([
            queued, {**queued, "id": "wrong-song"}, {**queued, "status": "done", "takes": []},
            {**queued, "playable": [{"waveform": [float("nan")]}]}, queued,
        ], kind="daydream")
        song_uri = "v1/songs/song-1"
        self.assertEqual((await self.call("POST", "generate", json={"prompt": "x"})).status, 404)
        self.assertEqual((await self.call("GET", song_uri)).status, 404)
        self.assertFalse(self.sessions.jobs)
        first, second = await asyncio.gather(
            self.call("POST", "v1/songs", json={"prompt": "x"}, headers={"Authorization": "caller-key"}),
            self.call("POST", "v1/songs", json={"prompt": "x", "variations": 1}),
        )
        self.assertEqual((first.status, second.status), (202, 202))
        self.assertEqual(await first.json(), queued)
        self.assertEqual(await second.json(), queued)
        self.assertEqual((await self.call("POST", "v1/songs", json={"prompt": "y"})).status, 409)
        self.assertEqual((await self.call("GET", song_uri, sid="other")).status, 404)
        self.assertEqual((await self.call("GET", "v1/songs/other")).status, 404)
        self.assertEqual(self.calls, [("POST", "/v1/songs", "Bearer private-key", {"prompt": "x", "variations": 1})])

        job = self.sessions.jobs[app_job_key("one")]
        deadline = job.deadline
        for _ in range(3):
            self.assertEqual((await self.call("GET", song_uri)).status, 503)
            self.assertEqual(job.deadline, deadline)
        self.assertEqual((await self.call("GET", song_uri)).status, 200)
        self.assertGreater(job.deadline, deadline)
        job.deadline = asyncio.get_running_loop().time() - 1
        self.assertEqual((await self.call("GET", song_uri)).status, 410)
        self.assertEqual((await self.call("POST", "v1/songs", json={"prompt": "x"})).status, 410)

    async def test_native_daydream_signals_completion_only_for_terminal_work(self):
        marker = "Livepeer-Session-Complete"
        headers = {"App-Job-Id": "ba" * 32, "Livepeer-Runner-Route": "daydream-route"}
        queued = {"id": "song-1", "status": "queued"}
        self.enterContext(patch.dict(os.environ, {"LR_APP_SESSION_COMPLETION": "1"}))
        await self.start([
            queued, web.json_response({"error": "retry"}, status=503),
            queued, {**queued, "status": "done", "takes": [{**TAKES[0], "stems_ready": False}]},
            {**queued, "status": "done", "takes": TAKES},
        ], kind="daydream")
        response = await self.client.post("/apps/o0/v1/songs", headers=headers, json={"prompt": "piano"})
        self.assertEqual(response.status, 202)
        self.assertNotIn(marker, response.headers)
        for status in (503, 200, 200):
            response = await self.client.get("/apps/o0/v1/songs/song-1", headers=headers)
            self.assertEqual(response.status, status)
            self.assertNotIn(marker, response.headers)
        response = await self.client.get("/apps/o0/v1/songs/song-1", headers=headers)
        self.assertEqual((response.status, response.headers[marker]), (200, "idle"))
        response = await self.client.post("/apps/o0/job/stop", headers=headers)
        self.assertEqual((response.status, response.headers[marker]), (204, "now"))
        self.assertFalse(self.sessions.jobs)

    async def test_stop_cancels_in_flight_preparation_and_native_poll(self):
        self.enterContext(patch.dict(os.environ, {"LR_APP_SESSION_COMPLETION": "1"}))
        for polling in (False, True):
            with self.subTest(polling=polling):
                started = asyncio.Event()
                cancelled = asyncio.Event()

                async def blocked(*args):
                    started.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()

                await self.start([{"id": "song-1", "status": "queued"}], kind="daydream")
                headers = {"App-Job-Id": "cb" * 32, "Livepeer-Runner-Route": "daydream-route"}
                if polling:
                    await self.client.post("/apps/o0/v1/songs", headers=headers, json={"prompt": "piano"})
                    method, url, operation = "GET", "/apps/o0/v1/songs/song-1", "get_song"
                else:
                    method, url, operation = "POST", "/apps/o0/v1/plan", "prepare"
                with patch.object(daydream.Songs, operation, blocked):
                    pending = asyncio.create_task(self.client.request(method, url, headers=headers, json={"prompt": "piano"}))
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        stopped = await self.client.post("/apps/o0/job/stop", headers=headers)
                        self.assertEqual(stopped.status, 204)
                        await asyncio.wait_for(cancelled.wait(), 1)
                        self.assertEqual((await asyncio.wait_for(pending, 1)).status, 410)
                    finally:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)

    async def test_ambiguous_submission_failures_replay_as_json_503(self):
        done = asyncio.Event()

        async def timed_out(_request):
            await done.wait()
            return web.json_response({"id": "late", "status": "queued"}, status=202)

        async def disconnected(request):
            request.transport.close()
            return web.Response()

        cases = (
            (502, "daydream_upstream_failure"), (504, "daydream_upstream_timeout"),
            (202, "daydream_upstream_failure"), (timed_out, "daydream_upstream_timeout"),
            (disconnected, "daydream_upstream_failure"),
        )
        try:
            for kind, endpoint in (("daydream", "v1/songs"), ("daydream-livepeer", "generate")):
                for upstream, error in cases:
                    with self.subTest(kind=kind, upstream=upstream):
                        reply = upstream if callable(upstream) else web.Response(
                            text="upstream error", status=upstream, headers={"Retry-After": "5"},
                        )
                        await self.start([reply], kind=kind, request_timeout=0.05)
                        payload = {"prompt": "x"}
                        for _ in range(2):
                            response = await self.call("POST", endpoint, json=payload)
                            if kind == "daydream-livepeer":
                                self.assertEqual(response.status, 202)
                                response = await self.result()
                            self.assertEqual(response.status, 503)
                            self.assertNotIn("Retry-After", response.headers)
                            body = await response.json()
                            if kind == "daydream-livepeer":
                                self.assertIn("daydream_generation_failed", body["error"])
                                self.assertEqual(body["upstream_error"], error)
                            else:
                                self.assertEqual(body["error"], error)
                        self.assertEqual(len(self.calls), 1)
        finally:
            done.set()

    async def test_permanent_invalid_poll_does_not_retry(self):
        for upstream in (web.Response(status=404, text="missing"),
                         web.json_response({"error": "not found", "upstream_status": 503}, status=404)):
            with self.subTest(body=upstream.body):
                await self.start([{"id": "song-1", "status": "queued"}, upstream])
                await self.generate({"prompt": "x"})
                result = await self.result()
                self.assertEqual(result.status, 503)
                body = await result.json()
                self.assertEqual(body.get("upstream_status", body.get("provider_status")), 404)
                self.assertEqual([call[0] for call in self.calls], ["POST", "GET"])

    async def test_terminal_native_refusal_replay_has_no_retry_after(self):
        await self.start([web.json_response({"error": "private-key"}, status=429, headers={"Retry-After": "5"})],
                         kind="daydream")
        for _ in range(2):
            response = await self.call("POST", "v1/songs", json={"prompt": "x"})
            self.assertEqual(response.status, 429)
            self.assertNotIn("Retry-After", response.headers)
            self.assertEqual(await response.json(), {"error": "[redacted]"})
        self.assertEqual(len(self.calls), 1)
