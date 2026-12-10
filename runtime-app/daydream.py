"""Daydream Songs backend for the managed runtime."""

import asyncio
from fractions import Fraction
import math
import os
import re
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from livepeer_live_runner.routes import add_routes
from livepeer_live_runner.sessions import Result, Sessions

APP_NAME = "daydream/music"
API_URL = "https://gen.daydream.live/v1"
POLL_S = 2
STEMS_S = 30
SONG_FIELDS = (
    "id", "kind", "status", "prompt", "duration", "bpm", "key", "loop", "seed",
    "variations", "created_at", "finished_at", "artist_names_removed", "inputs",
    "cue", "sounds_missing",
)
TAKE_FIELDS = (
    "n", "seed", "duration", "mp3_url", "wav_url", "stems_ready", "stems", "sounds_url", "video_url",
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


def song_input(payload):
    if not isinstance(payload, dict):
        raise ValueError("parameters must be a JSON object")
    for name in ("lyrics", "lyrics_prompt", "audio_url", "reference_audio_url", "source_url", "score"):
        value = payload.get(name)
        if value and not (
            name == "lyrics_prompt" and re.fullmatch(r"\s*\[?instrumental\]?\s*", str(value), re.I)
        ):
            raise ValueError(f"{name} is unsupported by the Daydream app")
    if payload.get("instrumental") is False:
        raise ValueError("Daydream does not generate vocals")

    inputs = {}
    has_cue = "cue" in payload
    has_picture = "picture" in payload or "image_url" in payload
    if has_picture:
        if has_cue or ("picture" in payload and "image_url" in payload):
            raise ValueError("send only one of picture, image_url, or cue")
        picture = payload.get("picture", payload.get("image_url"))
        if "picture" in payload and isinstance(picture, dict):
            picture = picture.get("download_url")
        inputs["picture"] = {"download_url": https_url(picture, "picture")}
    if "video" in payload:
        if not has_cue:
            raise ValueError("video is supported with a cue sheet")
        video = payload["video"]
        if not isinstance(video, dict) or video.keys() not in ({"url"}, {"key"}):
            raise ValueError("video must contain either url or key")
        if "url" in video:
            inputs["video"] = {"url": https_url(video["url"], "video.url")}
        elif isinstance(video["key"], str) and video["key"].strip():
            inputs["video"] = {"key": video["key"].strip()}
        else:
            raise ValueError("video.key must be a nonempty string")
    if "prompt" in payload or not (has_picture or has_cue):
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 400:
            raise ValueError("prompt must contain 1 to 400 characters")
        inputs["prompt"] = prompt.strip()

    for name, low, high, integer in (
        ("duration", 2 if has_cue or has_picture else 10, 120, False),
        ("bpm", 40 if has_picture else 60, 200, True),
        ("seed", 0, 2147483647, True),
        ("variations", 1, 2, True),
    ):
        if name not in payload:
            continue
        value = payload[name]
        check = bounded_integer if integer else bounded_number
        if not check(value, low, high):
            raise ValueError(f"{name} must be {'an integer' if integer else 'a number'} from {low} to {high}")
        inputs[name] = int(value) if integer else float(value)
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


def song_result(song):
    takes = song.get("takes")
    if not isinstance(takes, list) or not takes or not isinstance(takes[0], dict):
        return None
    try:
        url = https_url(takes[0].get("mp3_url"), "mp3_url")
    except ValueError:
        return None
    metadata = {name: song[name] for name in SONG_FIELDS if name in song}
    metadata["takes"] = [
        {name: take[name] for name in TAKE_FIELDS if name in take}
        for take in takes
        if isinstance(take, dict)
    ]
    if isinstance(video := song.get("video"), dict) and "cue" in video:
        metadata["video"] = {"cue": video["cue"]}
    if isinstance(sounds := song.get("sounds"), list):
        metadata["sounds"] = [
            {name: sound[name] for name in ("sound", "seconds", "wav_url") if name in sound}
            for sound in sounds if isinstance(sound, dict)
        ]
    return {"url": url, "metadata": {"daydream": metadata}}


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
                    method == "POST" and response.status in {400, 401, 402, 403, 429},
                )
            data = await response.json()
            if not isinstance(data, dict) or data.get("status") not in ("queued", "rendering", "done", "failed"):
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
                if exc.status not in {None, 408, 429, 500, 502, 503, 504}:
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
                    progress({"song_id": song_id, "status": status, "position": song.get("position")})
                    if status == "failed":
                        raise ProviderError("Daydream song generation failed")
                    if status == "done" and (result := song_result(song)) is not None:
                        first_mix = ready is None
                        ready = result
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
    admitted = set()

    def create_job(session_id, _name):
        if session_id in admitted:
            raise web.HTTPGone(text="application session ended")
        admitted.add(session_id)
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
        return web.json_response(job.status(), status=202)

    app.router.add_post(f"{route.path}/generate", generate)
    return sessions
