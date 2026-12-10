"""Daydream Songs backend for the managed runtime."""

import asyncio
import math
import os
import re

import aiohttp
from aiohttp import web

from livepeer_live_runner.routes import add_routes
from livepeer_live_runner.sessions import Result, Sessions

APP_NAME = "storyboard/daydream-music"
API_URL = "https://gen.daydream.live/v1"
POLL_S = 2
STEMS_S = 30
SONG_FIELDS = (
    "id", "kind", "status", "prompt", "duration", "bpm", "key", "loop", "seed",
    "variations", "created_at", "finished_at", "artist_names_removed",
)
TAKE_FIELDS = ("n", "seed", "duration", "mp3_url", "wav_url", "stems_ready", "stems")


def seconds(name, default):
    value = float(os.environ.get(name) or default)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def song_input(payload):
    if not isinstance(payload, dict):
        raise ValueError("parameters must be a JSON object")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 400:
        raise ValueError("prompt must contain 1 to 400 characters")
    for name in ("lyrics", "lyrics_prompt", "audio_url", "reference_audio_url", "source_url", "image_url"):
        value = payload.get(name)
        if value and not (
            name == "lyrics_prompt" and re.fullmatch(r"\s*\[?instrumental\]?\s*", str(value), re.I)
        ):
            raise ValueError(f"Daydream is prompt-only and instrumental; {name} is unsupported")
    if payload.get("instrumental") is False:
        raise ValueError("Daydream does not generate vocals")

    inputs = {"prompt": prompt.strip()}
    for name, low, high, integer in (
        ("duration", 10, 120, False),
        ("bpm", 60, 200, True),
        ("seed", 0, 2147483647, True),
        ("variations", 1, 2, True),
    ):
        if name not in payload:
            continue
        value = payload[name]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not low <= value <= high
            or (integer and not isinstance(value, int))
        ):
            raise ValueError(f"{name} must be {'an integer' if integer else 'a number'} from {low} to {high}")
        inputs[name] = value if integer else float(value)
    if "loop" in payload:
        if not isinstance(payload["loop"], bool):
            raise ValueError("loop must be a boolean")
        inputs["loop"] = payload["loop"]
    if "key" in payload:
        key = payload["key"]
        match = re.fullmatch(r"\s*([A-G])(#?)\s+(major|minor)\s*", key, re.I) if isinstance(key, str) else None
        if not match or (match[1].upper() in {"E", "B"} and match[2]):
            raise ValueError("key must name a major or minor key, such as C major")
        inputs["key"] = f"{match[1].upper()}{match[2]} {match[3].lower()}"
    return inputs


def song_result(song):
    takes = [
        {name: take[name] for name in TAKE_FIELDS if name in take}
        for take in song.get("takes", [])
        if isinstance(take, dict)
    ]
    if not takes or not isinstance(takes[0].get("mp3_url"), str) or not takes[0]["mp3_url"]:
        raise ValueError("Daydream completed without a playable mix")
    metadata = {name: song[name] for name in SONG_FIELDS if name in song}
    metadata["takes"] = takes
    return {"url": takes[0]["mp3_url"], "metadata": {"daydream": metadata}}


class ProviderError(Exception):
    def __init__(self, message, status=None, submission_refused=False):
        super().__init__(message)
        self.status = status
        self.submission_refused = submission_refused


class Songs:
    def __init__(self, http, base_url, timeout_s):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    async def request(self, method, path, **kwargs):
        async with self.http.request(method, self.base_url + path, allow_redirects=False, **kwargs) as response:
            if not 200 <= response.status < 300:
                raise ProviderError(
                    f"Daydream returned HTTP {response.status}",
                    response.status,
                    method == "POST" and response.status in {400, 401, 402, 429},
                )
            data = await response.json()
            if not isinstance(data, dict):
                raise ProviderError("Daydream returned an invalid response")
            return data

    async def poll(self, song_id):
        while True:
            await asyncio.sleep(POLL_S)
            try:
                return await self.request("GET", f"/songs/{song_id}")
            except (aiohttp.ClientError, TimeoutError, ValueError):
                continue
            except ProviderError as exc:
                if exc.status not in {408, 429, 500, 502, 503, 504}:
                    raise

    async def run(self, payload, progress):
        ready = None
        try:
            async with asyncio.timeout(self.timeout_s) as timeout:
                # A lost submission response can still represent an accepted song.
                song = await self.request("POST", "/songs", json=payload)
                song_id = song.get("id")
                if not isinstance(song_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", song_id):
                    raise ProviderError("Daydream returned an invalid song id")
                while True:
                    status = song.get("status")
                    if status not in ("queued", "rendering", "done", "failed"):
                        raise ProviderError("Daydream returned an invalid song status")
                    progress({"song_id": song_id, "status": status, "position": song.get("position")})
                    if status == "failed":
                        raise ProviderError("Daydream song generation failed")
                    if status == "done":
                        first_mix = ready is None
                        ready = song_result(song)
                        takes = ready["metadata"]["daydream"]["takes"]
                        if all(take.get("stems_ready") is not False for take in takes):
                            return Result(200, ready)
                        if first_mix:
                            deadline = asyncio.get_running_loop().time() + STEMS_S
                            timeout.reschedule(min(timeout.when(), deadline))
                    song = await self.poll(song_id)
        except Exception as exc:
            if ready is not None:
                ready["metadata"]["daydream"]["warnings"] = ["Stem collection ended; the mixes are ready."]
                return Result(200, ready)
            body = {"error": "daydream_generation_failed: generation or collection failed; do not automatically resubmit."}
            if isinstance(exc, ProviderError) and exc.status is not None:
                body["provider_status"] = exc.status
                if exc.submission_refused:
                    body["error"] = (
                        "daydream_generation_failed: daydream_submission_refused "
                        f"(HTTP {exc.status}); no Daydream song was created; do not automatically resubmit."
                    )
            return Result(502, body)

    async def cancel(self):
        # The session adapter cancels local polling. Daydream has no cancel endpoint.
        return None


def add_daydream_app(app, route, options, api_key):
    http = None
    api_url = os.environ.get("DAYDREAM_API_URL", API_URL)
    timeout_s = seconds("DAYDREAM_TIMEOUT_S", 600)

    async def provider_context(_app):
        nonlocal http
        async with aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as client:
            http = client
            yield

    if api_key:
        app.cleanup_ctx.append(provider_context)
    # A Node reservation may outlive the app lease and the bounded session history.
    submitted = set()

    def create_job(session_id, _name):
        if session_id in submitted:
            raise web.HTTPGone(text="application session ended")
        return Songs(http, api_url, timeout_s)

    sessions = Sessions(
        seconds("LR_DAYDREAM_LEASE_S", 60),
        create_job,
        initial_state="submitting",
        **options,
    )
    add_routes(app, sessions, route=route, sse_heartbeat=lambda: 10)

    async def generate(request):
        job = await sessions.lookup(request, route)
        if not api_key:
            raise web.HTTPServiceUnavailable(text="Daydream is unconfigured")
        try:
            payload = song_input(await request.json())
        except (ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        sessions.submit(job, payload)
        submitted.add(job.session_id)
        return web.json_response(job.status(), status=202)

    app.router.add_post(f"{route.path}/generate", generate)
    return sessions
