"""Daydream Songs backend for the managed runtime."""

import asyncio
from fractions import Fraction
import hmac
import json
import math
import os
import re
import time
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from jsonschema import Draft202012Validator

from daydream_schema import PARTS, PLAN_FIELDS, UPLOAD_INPUT, edit_schema
from livepeer_live_runner.routes import add_routes, add_stop_route, completion_headers
from livepeer_live_runner.sessions import Result, Sessions

MUSIC_APP = "daydream/music"
LIVEPEER_APP = "daydream/livepeer"
API_URL = "https://gen.daydream.live/v1"
POLL_S = 2
REQUEST_TIMEOUT_S = 30
SONG_INPUTS = {
    "prompt", "picture", "reference", "chords", "cue", "video", "duration", "bpm", "key", "loop", "seed", "variations",
}
SONG_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SONG_STATES = ("queued", "rendering", "done", "failed")
RETRY_POLL = {200, 408, 429, 500, 502, 503, 504}
SUBMISSION_REFUSALS = {400, 401, 402, 403, 429}
EDIT_TOKEN_TTL = 24 * 60 * 60
EDIT_INPUT = Draft202012Validator(edit_schema())
UPLOAD_VALIDATOR = Draft202012Validator(UPLOAD_INPUT)
PREPARATION_LIMITS = {"/plan": 4, "/uploads": 10}
SONG_FIELDS = (
    "id", "kind", "status", "prompt", "duration", "bpm", "key", "loop", "seed",
    "variations", "created_at", "finished_at", "artist_names_removed", "inputs",
    "cue", "sounds_missing", "edited", "edit_token",
)
TAKE_FIELDS = (
    "n", "seed", "duration", "mp3_url", "wav_url", "stems_ready", "stems", "sounds_url", "video_url",
    "waveform", "stem_waveforms", "sounds_waveform", "shape", "muted", "quiet",
)


def seconds(name, default):
    value = float(os.environ.get(name) or default)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def https_url(value, field):
    message = f"{field} must be an HTTPS URL without credentials"
    if not isinstance(value, str) or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError(message)
    try:
        url = urlsplit(value)
        hostname = (url.hostname or "").encode("idna").decode("ascii")
        port = url.port
    except ValueError:
        raise ValueError(message) from None
    if (
        url.scheme != "https" or not re.fullmatch(r"[a-z0-9.:-]+", hostname, re.I)
        or url.username is not None or port == 0
    ):
        raise ValueError(message)
    return value


def bounded_number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def bounded_integer(value, low, high):
    return bounded_number(value, low, high) and value == int(value)


def musical_key(value, field):
    match = re.fullmatch(r"\s*([A-G])(#?)\s+(major|minor)\s*", value, re.I) if isinstance(value, str) else None
    if not match or (match[1].upper() in {"E", "B"} and match[2]):
        raise ValueError(f"{field} must name a major or minor key, such as C major")
    return f"{match[1].upper()}{match[2]} {match[3].lower()}"


def cue_range(start, end, duration, minimum=0):
    if not bounded_number(start, 0, duration) or not bounded_number(end, 0, duration):
        return False
    length = cue_length(start, end)
    return length > 0 and length >= minimum


def cue_length(start, end):
    # Compare the decimal timestamps sent to Daydream at the exact range limits.
    return Fraction(str(end)) - Fraction(str(start))


def cue_time(value):
    return 0.0 if value == 0 else float(value)


def normalize_arrangement(sheet, cue, duration):
    previous_energy = None
    for index, section in enumerate(sheet.get("sections", [])):
        field = f"cue.sections[{index}]"
        if not isinstance(section, dict) or not cue_range(section.get("start"), section.get("end"), duration, 1):
            raise ValueError(f"{field} must be a range of at least one second within the soundtrack")
        energy = section.get("energy", 3)
        if not bounded_integer(energy, 1, 5):
            raise ValueError(f"{field}.energy must be an integer from 1 to 5")
        if previous_energy is not None and abs(energy - previous_energy) > 2:
            raise ValueError(f"{field}.energy must be within two steps of the previous section")
        previous_energy = energy
        parts = section.get("parts", {})
        if not isinstance(parts, dict) or any(
            name not in ("drums", "bass", "guitar", "keys", "other") or state not in ("on", "quiet", "off")
            for name, state in parts.items()
        ):
            raise ValueError(f"{field}.parts must set known instruments to on, quiet, or off")
        words = section.get("words", "")
        if not isinstance(words, str) or len(words) > 160:
            raise ValueError(f"{field}.words must be a string of up to 160 characters")
        normalized = {name: section[name] for name in ("parts", "words") if name in section}
        normalized.update(start=cue_time(section["start"]), end=cue_time(section["end"]))
        if "energy" in section:
            normalized["energy"] = int(energy)
        cue["sections"].append(normalized)
    hard_hits = 0
    for index, hit in enumerate(sheet.get("hits", [])):
        if (
            not isinstance(hit, dict) or not bounded_number(hit.get("at"), 0, duration)
            or hit.get("strength", "soft") not in ("soft", "hard")
        ):
            raise ValueError(f"cue.hits[{index}] must specify a time within the soundtrack and soft or hard strength")
        hard_hits += hit.get("strength") == "hard"
        normalized = {"at": cue_time(hit["at"])}
        if "strength" in hit:
            normalized["strength"] = hit["strength"]
        cue["hits"].append(normalized)
    if hard_hits > 2:
        raise ValueError("cue.hits can contain at most two hard hits")
    for index, span in enumerate(sheet.get("voice", [])):
        if not isinstance(span, list) or len(span) != 2 or not cue_range(span[0], span[1], duration):
            raise ValueError(f"cue.voice[{index}] must be a start and end within the soundtrack")
        cue["voice"].append([cue_time(span[0]), cue_time(span[1])])
    for name in ("bpm_low", "bpm_high"):
        if name in sheet:
            if not bounded_integer(sheet[name], 60, 200):
                raise ValueError(f"cue.{name} must be an integer from 60 to 200")
            cue[name] = int(sheet[name])
    if "bpm_low" in cue and "bpm_high" in cue and not 8 <= cue["bpm_high"] - cue["bpm_low"] <= 20:
        raise ValueError("cue.bpm_high must be 8 to 20 above cue.bpm_low")
    ending = sheet.get("ending", "button")
    if ending not in ("button", "hold", "fade"):
        raise ValueError("cue.ending must be button, hold, or fade")
    if ending != "button":
        cue["ending"] = ending
    key = sheet.get("key")
    if key is not None:
        cue["key"] = musical_key(key, "cue.key")


def cue_input(sheet, duration):
    if not isinstance(sheet, dict):
        raise ValueError("cue must be a JSON object")
    caption = sheet.get("caption")
    if not isinstance(caption, str) or not 1 <= len(caption.strip()) <= 300:
        raise ValueError("cue.caption must contain 1 to 300 characters")
    cue = {"caption": caption.strip()}
    for name in ("accents", "sections", "hits", "voice"):
        if name in sheet:
            if not isinstance(sheet[name], list):
                raise ValueError(f"cue.{name} must be an array")
            cue[name] = []
    if len(sheet.get("sections", [])) > 8:
        raise ValueError("cue.sections can contain at most 8 sections")
    accents = sheet.get("accents", [])
    if len(accents) > 60:
        raise ValueError("cue.accents can contain at most 60 placements")
    distinct_sounds = set()
    for index, accent in enumerate(accents):
        field = f"cue.accents[{index}]"
        if not isinstance(accent, dict):
            raise ValueError(f"{field} must be a JSON object")
        at, sound = accent.get("at"), accent.get("sound")
        if not bounded_number(at, 0, duration):
            raise ValueError(f"{field}.at must be in seconds within the soundtrack")
        if not isinstance(sound, str) or not 1 <= len(sound.strip()) <= 80:
            raise ValueError(f"{field}.sound must contain 1 to 80 characters")
        placement = {"at": cue_time(at), "sound": sound.strip()}
        length = None
        if "end" in accent:
            end = accent["end"]
            if type(end) in (int, float) and at <= end < math.inf:
                length = cue_length(at, end)
            if length is None or not 0.5 <= length <= 30:
                raise ValueError(f"{field}.end must be 0.5 to 30 seconds after at")
            placement["end"] = cue_time(end)
        for name, default, choices in (
            ("level", "normal", ("soft", "normal", "loud")), ("shape", "hit", ("hit", "swell")),
        ):
            value = accent.get(name, default)
            if value not in choices:
                raise ValueError(f"{field}.{name} must be one of {', '.join(choices)}")
            if value != default:
                placement[name] = value
        cue["accents"].append(placement)
        distinct_sounds.add((placement["sound"], length))
    if len(distinct_sounds) > 12:
        raise ValueError("cue.accents can contain at most 12 distinct sounds")
    normalize_arrangement(sheet, cue, duration)
    return cue


def song_input(payload, *, livepeer=False, plan=False, resolve_handle):
    if not isinstance(payload, dict):
        raise ValueError("parameters must be a JSON object")
    if livepeer:
        payload = payload.copy()
        if "image_url" in payload:
            if "picture" in payload:
                raise ValueError("send only one of picture or image_url")
            payload["picture"] = payload.pop("image_url")
        if payload.pop("instrumental", True) is not True:
            raise ValueError("Daydream generates instrumental music")
        lyrics = payload.pop("lyrics_prompt", None)
        if lyrics not in (None, "") and (not isinstance(lyrics, str) or not re.fullmatch(r"\s*\[?instrumental\]?\s*", lyrics, re.I)):
            raise ValueError("Daydream generates instrumental music")
    allowed = PLAN_FIELDS if plan else SONG_INPUTS
    from_plan = not plan and "plan_id" in payload
    if from_plan:
        allowed = {"plan_id", "seed", "variations"}
    if unsupported := payload.keys() - allowed:
        raise ValueError(f"unsupported Daydream inputs: {', '.join(sorted(unsupported))}")

    inputs = {}
    for name, low, high, cast in (("duration", 2, 120, float), ("bpm", 40, 200, int), ("seed", 0, 2147483647, int)):
        if name in payload:
            check = bounded_integer if cast is int else bounded_number
            if not check(payload[name], low, high):
                raise ValueError(f"{name} must be {'an integer' if cast is int else 'a number'} from {low} to {high}")
            inputs[name] = cast(payload[name])
    if not plan:
        if not bounded_integer(payload.get("variations", 1), 1, 1):
            raise ValueError("variations must be 1")
        inputs["variations"] = 1
    if from_plan:
        return {**inputs, "plan_id": resolve_handle(payload["plan_id"], "plan")}

    has_cue = "cue" in payload
    has_picture = "picture" in payload
    if has_cue and has_picture:
        raise ValueError("send only one of picture or cue")
    for name in ("picture", "reference"):
        if name in payload:
            media = payload[name]
            if name == "reference" and isinstance(media, dict) and media.keys() == {"key"}:
                inputs[name] = {"key": resolve_handle(media["key"], "audio")}
                continue
            if isinstance(media, dict) and media.keys() == {"download_url"}:
                media = media["download_url"]
            inputs[name] = {"download_url": https_url(media, name)}
    if "video" in payload:
        if not has_cue:
            raise ValueError("video is supported with a cue sheet")
        video = payload["video"]
        if isinstance(video, dict) and video.keys() == {"key"}:
            inputs["video"] = {"key": resolve_handle(video["key"], "video")}
        elif isinstance(video, dict) and video.keys() == {"url"}:
            inputs["video"] = {"url": https_url(video["url"], "video.url")}
        else:
            raise ValueError("video must contain an HTTPS url or a video upload key")
    if "prompt" in payload or not (has_picture or has_cue):
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 400:
            raise ValueError("prompt must contain 1 to 400 characters")
        inputs["prompt"] = prompt.strip()

    if "chords" in payload:
        chords = payload["chords"]
        if not isinstance(chords, str) or len(chords) > 600:
            raise ValueError("chords must be a string of up to 600 characters")
        inputs["chords"] = chords
    if "loop" in payload:
        if not isinstance(payload["loop"], bool):
            raise ValueError("loop must be a boolean")
        inputs["loop"] = payload["loop"]
    if "key" in payload:
        inputs["key"] = musical_key(payload["key"], "key")
    if has_cue:
        if "duration" not in inputs and "video" not in inputs:
            raise ValueError("a cue sheet requires duration or video")
        inputs["cue"] = cue_input(payload["cue"], 120 if "video" in inputs else inputs["duration"])
    return inputs


def upload_input(payload):
    if not UPLOAD_VALIDATOR.is_valid(payload):
        raise ValueError("send a supported audio or video MIME type and a byte count within its limit")
    return {**payload, "bytes": int(payload["bytes"])}


def edit_input(payload, resolve_handle):
    if not EDIT_INPUT.is_valid(payload):
        raise ValueError("invalid edit parameters")
    # Reject non-finite numbers before any provider request.
    json.dumps(payload, allow_nan=False)
    token = payload.pop("edit_token")

    def audio(source):
        if isinstance(source, dict) and "key" in source:
            return {"key": resolve_handle(source["key"], "audio")}
        if isinstance(source, dict):
            return {"url": https_url(source["url"], "edit audio")}
        return https_url(source, "edit audio")

    for part in payload.get("parts", {}).values():
        if "audio" in part:
            part["audio"] = audio(part["audio"])
        for follow in part.get("follow", {}).values():
            if follow["from"] not in PARTS:
                follow["from"] = audio(follow["from"])
    return token, payload


def primary_mix(song):
    try:
        return https_url(song["takes"][0]["mp3_url"], "mp3_url")
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def stems_ready(song):
    return all(take.get("stems_ready") is not False for take in song["takes"] if isinstance(take, dict))


def song_result(song):
    metadata = {name: song[name] for name in SONG_FIELDS if name in song}
    metadata["takes"] = [
        {name: take[name] for name in TAKE_FIELDS if name in take}
        for take in song["takes"]
        if isinstance(take, dict)
    ]
    if isinstance(video := song.get("video"), dict) and "cue" in video:
        metadata["video"] = {"cue": video["cue"]}
    if isinstance(sounds := song.get("sounds"), list):
        metadata["sounds"] = [
            {name: sound[name] for name in ("sound", "seconds", "wav_url") if name in sound}
            for sound in sounds if isinstance(sound, dict)
        ]
    return {"url": song["takes"][0]["mp3_url"], "metadata": {"daydream": metadata}}


class UpstreamFailure(Result):
    """A gateway-generated failure whose body records the observed HTTP status."""


def upstream_failure(method, *, timed_out=False, status=None, headers=None, song=True):
    body = {
        "error": "daydream_upstream_timeout" if timed_out else "daydream_upstream_failure",
        "message": "Daydream did not respond in time." if timed_out else "Daydream returned no usable response.",
    }
    if song and method == "POST" and status not in SUBMISSION_REFUSALS:
        body["message"] += " The submission may have been accepted. Do not automatically resubmit."
    if status is not None:
        body["upstream_status"] = status
    return UpstreamFailure(503, body, headers=headers if method == "GET" else None)


def public_body(value, key):
    if isinstance(value, dict):
        return {name: public_body(item, key) for name, item in value.items()
                if name not in ("access_token", "api_key", "edit_token") and key not in name}
    if isinstance(value, list):
        return [public_body(item, key) for item in value]
    if isinstance(value, str):
        return value.replace(key, "[redacted]")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Daydream returned a non-finite number")
    return value


class Songs:
    def __init__(self, http, base_url, timeout_s, *, livepeer):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.livepeer = livepeer
        self.handles = {kind: set() for kind in ("plan", "audio", "video")}
        self.preparation_calls = dict.fromkeys(PREPARATION_LIMITS, 0)
        self.preparing = False
        self.requests = set()
        self.edit_token = None

    def resolve_handle(self, handle, kind):
        if not isinstance(handle, str) or handle not in self.handles[kind]:
            raise ValueError(f"unknown {kind} handle for this reservation")
        return handle

    def api_key(self):
        return self.http.headers["Authorization"].removeprefix("Bearer ")

    def edit_signature(self, source_id, expiry):
        message = f"livepeer-daydream-edit-v1\n{self.base_url}\n{source_id}\n{expiry}"
        return hmac.digest(self.api_key().encode(), message.encode(), "sha256").hex()

    def authorize_edit(self, source_id, token):
        match = re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{64})", token)
        return bool(match and int(match[1]) > time.time() and hmac.compare_digest(
            match[2], self.edit_signature(source_id, match[1]),
        ))

    def with_edit_token(self, song):
        if song["status"] != "done":
            return song
        if self.edit_token is None:
            expiry = int(time.time()) + EDIT_TOKEN_TTL
            self.edit_token = f"{expiry}.{self.edit_signature(song['id'], expiry)}"
        return {**song, "edit_token": self.edit_token}

    async def request(self, method, path, *, song_id=None, payload=None):
        song = path not in PREPARATION_LIMITS
        expected = 202 if song and method == "POST" else 200
        key = self.api_key()
        status = headers = None

        def failure(*, timed_out=False):
            return upstream_failure(method, timed_out=timed_out, status=status, headers=headers, song=song)

        try:
            async with self.http.request(method, self.base_url + path, json=payload, allow_redirects=False) as response:
                status = response.status
                retry_after = response.headers.get("Retry-After")
                if retry_after and key not in retry_after and (method == "GET" or status == expected):
                    headers = {"Retry-After": retry_after}
                if status in (502, 504) or (status != expected and not 400 <= status < 600):
                    return failure(timed_out=status == 504)
                data = public_body(await response.json(), key)
                if not isinstance(data, dict) or (status != expected and not isinstance(data.get("error"), str)):
                    return failure()
                if song and status == expected:
                    returned_id = data.get("id")
                    if (data.get("status") not in SONG_STATES or not isinstance(returned_id, str)
                            or not SONG_ID.fullmatch(returned_id) or (song_id is not None and returned_id != song_id)
                            or (data["status"] == "done" and primary_mix(data) is None)):
                        return failure()
                return Result(status, data, headers=headers)
        except TimeoutError:
            return failure(timed_out=True)
        except (aiohttp.ClientError, RecursionError, ValueError):
            return failure()

    async def prepare(self, path, payload):
        reply = await self.request("POST", path, payload=payload)
        if reply.status != 200:
            return reply
        plan = path == "/plan"
        kind = "plan" if plan else payload["type"].split("/", 1)[0]
        handle = reply.body.get("plan_id" if plan else "key")
        if not isinstance(handle, str) or not handle.strip():
            return upstream_failure("POST", status=200, song=False)
        if not plan:
            expires = reply.body.get("expires_in")
            try:
                url = https_url(reply.body.get("upload_url"), "upload_url")
                if type(expires) is not int or expires <= 0:
                    raise ValueError("invalid upload expiry")
            except ValueError:
                return upstream_failure("POST", status=200, song=False)
            reply.body = {"upload_url": url, "expires_in": expires, "key": handle, kind: {"key": handle}}
        self.handles[kind].add(handle)
        return reply

    async def get_song(self, song_id):
        return await self.request("GET", f"/songs/{song_id}", song_id=song_id)

    async def poll(self, song_id):
        while True:
            await asyncio.sleep(POLL_S)
            reply = await self.get_song(song_id)
            status = reply.body.get("upstream_status") if isinstance(reply, UpstreamFailure) else reply.status
            if reply.status == 200 or (status is not None and status not in RETRY_POLL):
                return reply

    async def run(self, submission, progress):
        path, payload = submission
        if not self.livepeer:
            return await self.request("POST", path, payload=payload)
        ready = None
        failure = None
        method = "POST"
        try:
            async with asyncio.timeout(self.timeout_s):
                reply = await self.request("POST", path, payload=payload)
                while 200 <= reply.status < 300:
                    song = reply.body
                    song_id = song["id"]
                    status = song.get("status")
                    previews = {name: song[name] for name in ("parts", "playable", "takes") if name in song}
                    progress({"song_id": song_id, "status": status, "position": song.get("position"), **previews})
                    if status == "failed":
                        break
                    if status == "done":
                        ready = song_result(self.with_edit_token(song))
                        if stems_ready(song):
                            return Result(200, ready)
                    method = "GET"
                    reply = await self.poll(song_id)
                if not 200 <= reply.status < 300:
                    failure = reply
        except TimeoutError:
            failure = upstream_failure(method, timed_out=True)
        if ready is not None:
            ready["metadata"]["daydream"]["warnings"] = ["Stem collection ended; the mixes are ready."]
            return Result(200, ready)
        body = {"error": "daydream_generation_failed: generation or collection failed; do not automatically resubmit."}
        if failure is not None:
            status = failure.status
            if isinstance(failure, UpstreamFailure):
                body = {**failure.body, **body, "upstream_error": failure.body["error"]}
                status = failure.body.get("upstream_status")
            else:
                body["provider_status"] = failure.status
            if method == "POST" and status in SUBMISSION_REFUSALS:
                body["provider_status"] = status
                body["error"] = (
                    "daydream_generation_failed: daydream_submission_refused "
                    f"(HTTP {status}); no Daydream song was created; do not automatically resubmit."
                )
        return Result(503, body)

    async def cancel(self):
        requests = tuple(self.requests)
        for task in requests:
            task.cancel()
        await asyncio.gather(*requests, return_exceptions=True)


def add_daydream_app(app, route, options, api_key):
    http = None
    api_url = os.environ.get("DAYDREAM_API_URL", API_URL)
    livepeer = route.name == LIVEPEER_APP
    timeout_s = seconds("DAYDREAM_TIMEOUT_S", 600) if livepeer else None

    async def provider_context(_app):
        nonlocal http
        async with aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as client:
            http = client
            yield

    if api_key:
        app.cleanup_ctx.append(provider_context)

    sessions = Sessions(
        seconds("LR_DAYDREAM_LEASE_S", 60),
        lambda _sid, _name: Songs(http, api_url, timeout_s, livepeer=livepeer),
        initial_state="submitting",
        **options,
    )

    async def post(request):
        job = await sessions.lookup(request, route)
        if not api_key:
            return web.json_response({"error": "daydream_unconfigured", "message": "Daydream is unconfigured."}, status=503)
        backend = job.backend
        path = "/songs"
        try:
            raw = await request.json()
            operation = request.match_info.route.name
            if operation == "plan":
                path = "/plan"
                payload = song_input(raw, plan=True, resolve_handle=backend.resolve_handle)
            elif operation == "uploads":
                path = "/uploads"
                payload = upload_input(raw)
            elif "id" in request.match_info:
                source_id, version = request.match_info["id"], request.match_info["n"]
                token, payload = edit_input(raw, backend.resolve_handle)
                if not SONG_ID.fullmatch(source_id) or version not in ("1", "2") or not backend.authorize_edit(source_id, token):
                    raise web.HTTPNotFound(text="song not found")
                path = f"/songs/{source_id}/{version}/edit"
            else:
                payload = song_input(raw, livepeer=livepeer, resolve_handle=backend.resolve_handle)
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": "invalid", "message": str(exc)}, status=400)
        if path in PREPARATION_LIMITS:
            return await prepare(job, path, payload)
        if backend.preparing:
            raise web.HTTPConflict(text="Wait for the preparation request to finish")
        sessions.submit(job, (path, payload))
        if livepeer:
            return web.json_response(job.status(), status=202)
        try:
            await asyncio.shield(job.execution)
        except asyncio.CancelledError:
            if not job.execution.cancelled():
                raise
        require_live(job)
        headers = completion_headers(sessions, job.result.status)
        return native_response(job.result, backend, headers=headers)

    async def prepare(job, path, payload):
        backend = job.backend
        require_live(job)
        if job.payload_key is not None or backend.preparing:
            raise web.HTTPConflict(text="Preparation requires an idle reservation before submission")
        if backend.preparation_calls[path] >= PREPARATION_LIMITS[path]:
            return web.json_response({"error": "limit", "message": "Reservation preparation limit reached."}, status=429)
        backend.preparation_calls[path] += 1
        backend.preparing = True
        try:
            reply = await run_job_request(job, backend.prepare(path, payload))
            if reply.status == 200:
                sessions.renew(job)
            return native_response(reply)
        finally:
            backend.preparing = False

    async def get_song(request):
        job = await sessions.lookup(request, route, admit=False)
        song_id = request.match_info["id"]
        if job.result is None or job.result.status != 202 or job.result.body["id"] != song_id:
            raise web.HTTPNotFound(text="song not found")
        reply = await run_job_request(job, job.backend.get_song(song_id))
        headers = None
        if reply.status == 200:
            sessions.renew(job)
            state = reply.body["status"]
            if state == "failed" or (state == "done" and stems_ready(reply.body)):
                headers = completion_headers(sessions, reply.status)
        return native_response(reply, job.backend, headers=headers)

    async def heartbeat(request):
        job = await sessions.lookup(request, route)
        sessions.renew(job)
        return web.Response(status=204)

    if livepeer:
        add_routes(app, sessions, route=route, sse_heartbeat=lambda: 10)
        app.router.add_post(f"{route.path}/generate", post)

        async def protect_result(request, response):
            if request.path == f"{route.path}/result":
                response.headers["Cache-Control"] = "no-store"

        app.on_response_prepare.append(protect_result)
    else:
        add_stop_route(app, sessions, route)
        app.router.add_post(f"{route.path}/v1/songs", post)
        app.router.add_get(f"{route.path}/v1/songs/{{id}}", get_song, allow_head=False)
        app.router.add_post(f"{route.path}/heartbeat", heartbeat)
    app.router.add_post(f"{route.path}/v1/songs/{{id}}/{{n}}/edit", post)
    app.router.add_post(f"{route.path}/v1/plan", post, name="plan")
    app.router.add_post(f"{route.path}/v1/uploads", post, name="uploads")
    return sessions


async def run_job_request(job, operation):
    task = asyncio.create_task(operation)
    job.backend.requests.add(task)
    try:
        reply = await task
    except asyncio.CancelledError:
        require_live(job)
        raise
    finally:
        job.backend.requests.discard(task)
    require_live(job)
    return reply


def require_live(job):
    if job.state == "released" or job.deadline <= asyncio.get_running_loop().time():
        raise web.HTTPGone(text="application session ended")


def native_response(reply, songs=None, *, headers=None):
    body = songs.with_edit_token(reply.body) if songs is not None and reply.status in (200, 202) else reply.body
    return web.json_response(body, status=reply.status, headers={
        "Cache-Control": "no-store", **(reply.headers or {}), **(headers or {}),
    })
